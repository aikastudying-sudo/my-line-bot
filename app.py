"""
LINE健康コンビニBot
- 通常モード：気分とコンビニを選んで健康商品を提案
- ダイエットモード：Gemini APIで様々な性格の栄養士が商品を提案
"""

import os
import json
import logging
from google import genai
from google.genai import types
from flask import Flask, request, abort
from linebot.v3 import WebhookHandler
from linebot.v3.exceptions import InvalidSignatureError
from linebot.v3.messaging import (
    Configuration,
    ApiClient,
    MessagingApi,
    ReplyMessageRequest,
    TextMessage,
    FlexMessage,
    FlexContainer,
    QuickReply,
    QuickReplyItem,
    MessageAction,
    PostbackAction,
)
from linebot.v3.webhooks import (
    MessageEvent,
    TextMessageContent,
    PostbackEvent,
)

app = Flask(__name__)

# ── ロギング設定 ──────────────────────────────────────────
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ── 環境変数チェック ──────────────────────────────────────
required_env_vars = ["LINE_CHANNEL_ACCESS_TOKEN", "LINE_CHANNEL_SECRET", "GEMINI_API_KEY"]
for var in required_env_vars:
    if not os.environ.get(var):
        logger.error(f"Environment variable {var} is not set")
        raise ValueError(f"Environment variable {var} is not set")

LINE_CHANNEL_ACCESS_TOKEN = os.environ.get("LINE_CHANNEL_ACCESS_TOKEN")
LINE_CHANNEL_SECRET = os.environ.get("LINE_CHANNEL_SECRET")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")

configuration = Configuration(access_token=LINE_CHANNEL_ACCESS_TOKEN)
handler = WebhookHandler(LINE_CHANNEL_SECRET)

# 新しいSDKのクライアント初期化
gemini_client = genai.Client(api_key=GEMINI_API_KEY)
GEMINI_MODEL = "gemini-2.0-flash-lite"

# ── ユーザーセッション管理 ────────────────────────────────
user_sessions: dict[str, dict] = {}

try:
    import redis
    redis_client = redis.Redis(
        host=os.environ.get("REDIS_HOST", "localhost"),
        port=int(os.environ.get("REDIS_PORT", 6379)),
        db=0,
        decode_responses=True,
        socket_connect_timeout=5,
    )
    redis_client.ping()
    USE_REDIS = True
    logger.info("Redis connected")
except Exception as e:
    logger.warning(f"Redis not available, using memory session: {e}")
    USE_REDIS = False


def get_user_session(user_id: str) -> dict:
    if USE_REDIS:
        try:
            data = redis_client.get(f"session:{user_id}")
            return json.loads(data) if data else {}
        except Exception as e:
            logger.error(f"Redis get error: {e}")
    return user_sessions.get(user_id, {})


def set_user_session(user_id: str, session: dict):
    if USE_REDIS:
        try:
            redis_client.setex(f"session:{user_id}", 3600, json.dumps(session))
            return
        except Exception as e:
            logger.error(f"Redis set error: {e}")
    user_sessions[user_id] = session


def delete_user_session(user_id: str):
    if USE_REDIS:
        try:
            redis_client.delete(f"session:{user_id}")
            return
        except Exception as e:
            logger.error(f"Redis delete error: {e}")
    user_sessions.pop(user_id, None)


# ── 定数 ──────────────────────────────────────────────────
MOODS = ["元気", "疲れ気味", "ストレス", "眠い", "胃が重い", "風邪気味"]
CONBINIS = ["セブンイレブン", "ファミリーマート", "ローソン"]
NUTRITIONIST_TYPES = ["優しい", "毒舌", "ストイック", "励ます系"]

# ── Flex / QuickReply ヘルパー ────────────────────────────

def make_bubble(title: str, body_text: str, color: str = "#00B900") -> dict:
    return {
        "type": "bubble",
        "header": {
            "type": "box",
            "layout": "vertical",
            "backgroundColor": color,
            "contents": [
                {
                    "type": "text",
                    "text": title,
                    "color": "#FFFFFF",
                    "weight": "bold",
                    "size": "md",
                    "wrap": True,
                }
            ],
        },
        "body": {
            "type": "box",
            "layout": "vertical",
            "contents": [
                {
                    "type": "text",
                    "text": body_text,
                    "wrap": True,
                    "size": "sm",
                    "color": "#333333",
                }
            ],
        },
    }


def make_quick_reply_text(label: str, text: str) -> dict:
    return {"type": "action", "action": {"type": "message", "label": label, "text": text}}


def quick_reply_message(text: str, items: list[dict]) -> TextMessage:
    return TextMessage(text=text, quickReply={"items": items})


# 下部に「最初からやり直す（モード選択を出す）」ボタン1つだけを表示
def restart_quick_reply() -> QuickReply:
    return QuickReply(
        items=[
            QuickReplyItem(
                action=PostbackAction(
                    label="🔄 最初からやり直す",
                    data="action=show_menu",
                    displayText="最初からやり直す"
                )
            )
        ]
    )


# ── モード選択 ────────────────────────────────────────────

def send_mode_select(reply_token: str, api: MessagingApi):
    flex = {
        "type": "bubble",
        "body": {
            "type": "box",
            "layout": "vertical",
            "spacing": "md",
            "contents": [
                {"type": "text", "text": "🥗 健康コンビニBot", "weight": "bold", "size": "xl"},
                {"type": "text", "text": "モードを選んでください", "color": "#888888", "size": "sm"},
            ],
        },
        "footer": {
            "type": "box",
            "layout": "vertical",
            "spacing": "sm",
            "contents": [
                {
                    "type": "button",
                    "style": "primary",
                    "color": "#00B900",
                    "action": {
                        "type": "postback",
                        "label": "🌿 通常モード",
                        "data": "mode=normal",
                        "displayText": "通常モードを選択",
                    },
                },
                {
                    "type": "button",
                    "style": "primary",
                    "color": "#FF6B6B",
                    "action": {
                        "type": "postback",
                        "label": "🔥 ダイエットモード",
                        "data": "mode=diet",
                        "displayText": "ダイエットモードを選択",
                    },
                },
            ],
        },
    }
    api.reply_message(
        ReplyMessageRequest(
            reply_token=reply_token,
            messages=[FlexMessage(alt_text="モード選択", contents=FlexContainer.from_dict(flex))],
        )
    )


def send_mood_select(reply_token: str, api: MessagingApi):
    items = [make_quick_reply_text(m, f"気分:{m}") for m in MOODS]
    api.reply_message(
        ReplyMessageRequest(reply_token=reply_token, messages=[quick_reply_message("今日の気分は？", items)])
    )


def send_conbini_select(reply_token: str, api: MessagingApi):
    items = [make_quick_reply_text(c, f"コンビニ:{c}") for c in CONBINIS]
    api.reply_message(
        ReplyMessageRequest(reply_token=reply_token, messages=[quick_reply_message("どのコンビニにいますか？", items)])
    )


def send_nutritionist_select(reply_token: str, api: MessagingApi):
    items = [make_quick_reply_text(t, f"栄養士:{t}") for t in NUTRITIONIST_TYPES]
    api.reply_message(
        ReplyMessageRequest(reply_token=reply_token, messages=[quick_reply_message("どんな栄養士に相談する？", items)])
    )


# ── Gemini API 呼び出し ───────────────────────────────────

def call_gemini(prompt: str) -> str:
    response = gemini_client.models.generate_content(
        model=GEMINI_MODEL,
        contents=prompt,
    )
    return response.text


def get_normal_recommendation(mood: str, conbini: str) -> str:
    try:
        prompt = f"""
あなたは管理栄養士です。
今日の気分：{mood}
コンビニ：{conbini}

{conbini}で買える一番健康に良い商品を1〜3品提案してください。
・商品名（実在する商品）
・なぜ今日の気分にいいのか
・おすすめポイント
を簡潔に、LINEで読みやすい形式で返してください。
"""
        result = call_gemini(prompt)
        logger.info(f"Normal recommendation: {mood} / {conbini}")
        return result
    except Exception as e:
        logger.error(f"Gemini error (normal): {e}")
        return "申し訳ありません。AIによる提案が一時的に利用できません。"


def get_diet_recommendation(mood: str, nutritionist_type: str) -> str:
    try:
        personality_map = {
            "優しい": "とても優しく寄り添うように、温かい言葉で励ましながら",
            "毒舌": "毒舌キャラとして、辛口コメントを交えながらも的確に（でも愛のある毒舌で）",
            "ストイック": "ストイックに結果にこだわり、感情抜きで科学的根拠に基づいて",
            "励ます系": "ポジティブで熱血に、全力で背中を押しながら",
        }
        personality = personality_map.get(nutritionist_type, "丁寧に")
        prompt = f"""
あなたは{nutritionist_type}な性格の管理栄養士です。
今日の気分：{mood}
{personality}アドバイスしてください。

セブンイレブン・ファミリーマート・ローソンそれぞれで
ダイエット中に買うべき具体的な商品（実在する商品名）を1〜2品ずつ提案してください。

・各コンビニの商品名とその理由
・{nutritionist_type}らしいキャラクターのコメントも一言添えて
・LINEで読みやすい形式で
 *全体300文字以内*
"""
        result = call_gemini(prompt)
        logger.info(f"Diet recommendation: {mood} / {nutritionist_type}")
        return result
    except Exception as e:
        logger.error(f"Gemini error (diet): {e}")
        return "申し訳ありません。AIによる提案が一時的に利用できません。"


# ── メッセージ処理 ────────────────────────────────────────

def handle_text(user_id: str, text: str, reply_token: str, api: MessagingApi):
    session = get_user_session(user_id)

    # 【確実な分岐】テキストを1つずつ厳密に見て、次の画面へ案内する
    if text == "通常モードを選択":
        session["mode"] = "normal"
        set_user_session(user_id, session)
        send_mood_select(reply_token, api)
        return

    if text == "ダイエットモードを選択":
        session["mode"] = "diet"
        set_user_session(user_id, session)
        send_mood_select(reply_token, api)
        return

    if text.startswith("気分:"):
        mood = text.replace("気分:", "")
        session["mood"] = mood
        set_user_session(user_id, session)
        if session.get("mode") == "diet":
            send_nutritionist_select(reply_token, api)
        else:
            send_conbini_select(reply_token, api)
        return

    if text.startswith("コンビニ:"):
        conbini = text.replace("コンビニ:", "")
        mood = session.get("mood", "元気")
        recommendation = get_normal_recommendation(mood, conbini)
        bubble = make_bubble(f"🏪 {conbini} のおすすめ（{mood}の日）", recommendation, "#00B900")
        api.reply_message(
            ReplyMessageRequest(
                reply_token=reply_token,
                messages=[
                    FlexMessage(alt_text="健康商品のおすすめ", contents=FlexContainer.from_dict(bubble)),
                    TextMessage(text="もう一度試すには下のボタンをタップしてね！", quickReply=restart_quick_reply()),
                ],
            )
        )
        delete_user_session(user_id)
        return

    if text.startswith("栄養士:"):
        nutritionist_type = text.replace("栄養士:", "")
        mood = session.get("mood", "元気")
        recommendation = get_diet_recommendation(mood, nutritionist_type)
        bubble = make_bubble(f"🔥 {nutritionist_type}栄養士のダイエット提案", recommendation, "#FF6B6B")
        api.reply_message(
            ReplyMessageRequest(
                reply_token=reply_token,
                messages=[
                    FlexMessage(alt_text="ダイエット商品のおすすめ", contents=FlexContainer.from_dict(bubble)),
                    TextMessage(text="もう一度試すには下のボタンをタップしてね！", quickReply=restart_quick_reply()),
                ],
            )
        )
        delete_user_session(user_id)
        return

    # 「スタート」などの場合は最初の画面を出す
    send_mode_select(reply_token, api)


def handle_postback(user_id: str, data: str, reply_token: str, api: MessagingApi):
    params = dict(item.split("=") for item in data.split("&"))
    session = get_user_session(user_id)
    
    # 「最初からやり直す」が押されたら、モード選択メニューを再表示する
    if params.get("action") == "show_menu":
        delete_user_session(user_id)
        send_mode_select(reply_token, api)
        return

    if "mode" in params:
        session["mode"] = params["mode"]
        set_user_session(user_id, session)
        send_mood_select(reply_token, api)


# ── Webhook ───────────────────────────────────────────────

@app.route("/callback", methods=["POST"])
def callback():
    signature = request.headers["X-Line-Signature"]
    body = request.get_data(as_text=True)
    try:
        handler.handle(body, signature)
        logger.info("Webhook processed successfully")
    except InvalidSignatureError:
        logger.error("Invalid LINE signature")
        abort(400)
    except Exception as e:
        logger.error(f"Webhook error: {e}")
        abort(500)
    return "OK"


@handler.add(MessageEvent, message=TextMessageContent)
def handle_all_messages(event: MessageEvent):
    user_id = event.source.user_id
    user_text = event.message.text.strip()

    try:
        with ApiClient(configuration) as api_client:
            api = MessagingApi(api_client)

            # 【ここを最もシンプルに修正】
            # システムが処理すべき正規の文字・形式のみを完全に指定
            is_valid_command = (
                user_text in ["スタート", "通常モードを選択", "ダイエットモードを選択", "最初からやり直す"] or
                user_text.startswith("気分:") or
                user_text.startswith("コンビニ:") or
                user_text.startswith("栄養士:")
            )

            # 正しいコマンドであれば、一切の余計な処理を挟まずにhandle_textへ直行させる
            if is_valid_command:
                handle_text(user_id, user_text, event.reply_token, api)
                return

            # それ以外の「本当の自由入力」のときだけ、お断りメッセージとリセットボタンを出す
            guide_text = "メッセージありがとう！下のボタンをタップすると最初のメニューに戻るよ👇"
            api.reply_message(
                ReplyMessageRequest(
                    reply_token=event.reply_token,
                    messages=[
                        TextMessage(text=guide_text, quickReply=restart_quick_reply())
                    ],
                )
            )
    except Exception as e:
        logger.error(f"Error in handle_all_messages: {e}")
        try:
            with ApiClient(configuration) as api_client:
                api = MessagingApi(api_client)
                api.reply_message(
                    ReplyMessageRequest(
                        reply_token=event.reply_token,
                        messages=[TextMessage(text="少し時間が経ってからもう一度送ってみてね！")],
                    )
                )
        except Exception:
            pass


@handler.add(PostbackEvent)
def on_postback(event: PostbackEvent):
    with ApiClient(configuration) as api_client:
        api = MessagingApi(api_client)
        handle_postback(event.source.user_id, event.postback.data, event.reply_token, api)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    app.run(host="0.0.0.0", port=port, debug=False)
