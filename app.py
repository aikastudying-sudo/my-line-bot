"""
LINE健康コンビニBot
- 通常モード：気分とコンビニを選んで健康商品を提案
- ダイエットモード：Gemini APIで様々な性格の栄養士が商品を提案
"""

import os
import json
import logging
import google.generativeai as genai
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
genai.configure(api_key=GEMINI_API_KEY)

# ── ユーザーセッション管理 ────────────────────────────────
# 開発環境用：メモリ保存
# 本番環境はRedisに置き換え推奨
user_sessions: dict[str, dict] = {}

# Redis接続（本番環境用）
try:
    import redis
    redis_client = redis.Redis(
        host=os.environ.get("REDIS_HOST", "localhost"),
        port=int(os.environ.get("REDIS_PORT", 6379)),
        db=0,
        decode_responses=True,
        socket_connect_timeout=5
    )
    # 接続テスト
    redis_client.ping()
    USE_REDIS = True
    logger.info("Redis connected")
except Exception as e:
    logger.warning(f"Redis not available, using memory session: {e}")
    USE_REDIS = False


def get_user_session(user_id: str) -> dict:
    """ユーザーセッションを取得"""
    if USE_REDIS:
        try:
            data = redis_client.get(f"session:{user_id}")
            return json.loads(data) if data else {}
        except Exception as e:
            logger.error(f"Redis get error: {e}")
            return user_sessions.get(user_id, {})
    else:
        return user_sessions.get(user_id, {})


def set_user_session(user_id: str, session: dict):
    """ユーザーセッションを保存"""
    if USE_REDIS:
        try:
            redis_client.setex(f"session:{user_id}", 3600, json.dumps(session))
        except Exception as e:
            logger.error(f"Redis set error: {e}")
            user_sessions[user_id] = session
    else:
        user_sessions[user_id] = session


def delete_user_session(user_id: str):
    """ユーザーセッションを削除"""
    if USE_REDIS:
        try:
            redis_client.delete(f"session:{user_id}")
        except Exception as e:
            logger.error(f"Redis delete error: {e}")
            user_sessions.pop(user_id, None)
    else:
        user_sessions.pop(user_id, None)


# ── 定数 ──────────────────────────────────────────────────
MOODS = ["元気", "疲れ気味", "ストレス", "眠い", "胃が重い", "風邪気味"]
CONBINIS = ["セブンイレブン", "ファミリーマート", "ローソン"]
NUTRITIONIST_TYPES = ["優しい", "毒舌", "ストイック", "励ます系"]

# ── Flex Message ヘルパー ─────────────────────────────────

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
    return {
        "type": "action",
        "action": {"type": "message", "label": label, "text": text},
    }


def make_postback_action(label: str, data: str, display: str = "") -> dict:
    return {
        "type": "action",
        "action": {
            "type": "postback",
            "label": label,
            "data": data,
            "displayText": display or label,
        },
    }


def quick_reply_message(text: str, items: list[dict]) -> TextMessage:
    return TextMessage(
        text=text,
        quickReply={"items": items},
    )


# ── モード選択メッセージ ──────────────────────────────────

def send_mode_select(reply_token: str, api: MessagingApi):
    flex = {
        "type": "bubble",
        "body": {
            "type": "box",
            "layout": "vertical",
            "spacing": "md",
            "contents": [
                {
                    "type": "text",
                    "text": "🥗 健康コンビニBot",
                    "weight": "bold",
                    "size": "xl",
                },
                {
                    "type": "text",
                    "text": "モードを選んでください",
                    "color": "#888888",
                    "size": "sm",
                },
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
            messages=[
                FlexMessage(
                    alt_text="モード選択",
                    contents=FlexContainer.from_dict(flex),
                )
            ],
        )
    )


# ── 気分選択 ─────────────────────────────────────────────

def send_mood_select(reply_token: str, api: MessagingApi):
    items = [make_quick_reply_text(m, f"気分:{m}") for m in MOODS]
    api.reply_message(
        ReplyMessageRequest(
            reply_token=reply_token,
            messages=[quick_reply_message("今日の気分は？", items)],
        )
    )


# ── コンビニ選択 ──────────────────────────────────────────

def send_conbini_select(reply_token: str, api: MessagingApi):
    items = [make_quick_reply_text(c, f"コンビニ:{c}") for c in CONBINIS]
    api.reply_message(
        ReplyMessageRequest(
            reply_token=reply_token,
            messages=[quick_reply_message("どのコンビニにいますか？", items)],
        )
    )


# ── 栄養士タイプ選択（ダイエットモード） ─────────────────

def send_nutritionist_select(reply_token: str, api: MessagingApi):
    items = [make_quick_reply_text(t, f"栄養士:{t}") for t in NUTRITIONIST_TYPES]
    api.reply_message(
        ReplyMessageRequest(
            reply_token=reply_token,
            messages=[quick_reply_message("どんな栄養士に相談する？", items)],
        )
    )


# ── Gemini API 呼び出し ───────────────────────────────────

def get_normal_recommendation(mood: str, conbini: str) -> str:
    """通常モード：気分に合わせた商品推奨"""
    try:
        genai.configure(api_key=GEMINI_API_KEY, transport='rest')
        model = genai.GenerativeModel("gemini-1.5-flash-latest")
        prompt = f"""
あなたは管理栄養士です。
今日の気分：{mood}
コンビニ：{conbini}

上記の条件で、{conbini}で買える一番健康に良い商品を1〜3品提案してください。
・商品名（実在する商品）
・なぜ今日の気分にいいのか
・おすすめポイント
を簡潔に、LINEメッセージとして読みやすい形式で返してください。
"""
        response = model.generate_content(prompt, timeout=30)
        logger.info(f"Gemini recommendation generated for {mood} at {conbini}")
        return response.text
    except Exception as e:
        logger.error(f"Gemini API Error (normal mode): {e}")
        return f"申し訳ございません。AI による提案が一時的に利用できません。\nエラー: {str(e)}"


def get_diet_recommendation(mood: str, nutritionist_type: str) -> str:
    """ダイエットモード：様々な性格の栄養士が提案"""
    try:
        genai.configure(api_key=GEMINI_API_KEY, transport='rest')
        model = genai.GenerativeModel("gemini-1.5-flash-latest")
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

全体を300文字以内でまとめてください。
"""
        response = model.generate_content(prompt, timeout=30)
        logger.info(f"Gemini recommendation generated for diet mode ({nutritionist_type})")
        return response.text
    except Exception as e:
        logger.error(f"Gemini API Error (diet mode): {e}")
        return f"申し訳ございません。AI による提案が一時的に利用できません。\nエラー: {str(e)}"


# ── メッセージ処理 ────────────────────────────────────────

def handle_text(user_id: str, text: str, reply_token: str, api: MessagingApi):
    session = get_user_session(user_id)

    # 気分の返答
    if text.startswith("気分:"):
        mood = text.replace("気分:", "")
        session["mood"] = mood
        set_user_session(user_id, session)
        mode = session.get("mode", "normal")

        if mode == "diet":
            send_nutritionist_select(reply_token, api)
        else:
            send_conbini_select(reply_token, api)
        return

    # コンビニの返答（通常モード）
    if text.startswith("コンビニ:"):
        conbini = text.replace("コンビニ:", "")
        mood = session.get("mood", "元気")
        recommendation = get_normal_recommendation(mood, conbini)

        bubble = make_bubble(
            f"🏪 {conbini} のおすすめ（{mood}の日）",
            recommendation,
            "#00B900",
        )
        api.reply_message(
            ReplyMessageRequest(
                reply_token=reply_token,
                messages=[
                    FlexMessage(
                        alt_text="健康商品のおすすめ",
                        contents=FlexContainer.from_dict(bubble),
                    ),
                    TextMessage(text="もう一度試すには「スタート」と送ってください！"),
                ],
            )
        )
        delete_user_session(user_id)
        return

    # 栄養士タイプの返答（ダイエットモード）
    if text.startswith("栄養士:"):
        nutritionist_type = text.replace("栄養士:", "")
        mood = session.get("mood", "元気")
        recommendation = get_diet_recommendation(mood, nutritionist_type)

        bubble = make_bubble(
            f"🔥 {nutritionist_type}栄養士のダイエット提案",
            recommendation,
            "#FF6B6B",
        )
        api.reply_message(
            ReplyMessageRequest(
                reply_token=reply_token,
                messages=[
                    FlexMessage(
                        alt_text="ダイエット商品のおすすめ",
                        contents=FlexContainer.from_dict(bubble),
                    ),
                    TextMessage(text="もう一度試すには「スタート」と送ってください！"),
                ],
            )
        )
        delete_user_session(user_id)
        return

    # スタート or 初回
    send_mode_select(reply_token, api)


def handle_postback(user_id: str, data: str, reply_token: str, api: MessagingApi):
    params = dict(item.split("=") for item in data.split("&"))
    session = get_user_session(user_id)

    if "mode" in params:
        session["mode"] = params["mode"]
        set_user_session(user_id, session)
        send_mood_select(reply_token, api)


# ── Webhook エンドポイント ────────────────────────────────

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
def on_message(event: MessageEvent):
    try:
        with ApiClient(configuration) as api_client:
            api = MessagingApi(api_client)
            handle_text(
                event.source.user_id,
                event.message.text.strip(),
                event.reply_token,
                api,
            )
    except Exception as e:
        logger.error(f"Message handler error: {e}")
@handler.add(MessageEvent, message=TextMessageContent)
def handle_all_messages(event: MessageEvent):
    user_id = event.source.user_id
    user_text = event.message.text.strip()
    
    # 1. 「スタート」や「気分:」などの特殊なキーワードの処理（既存の handle_text を使う）
    # 2. それ以外の自由な会話は Gemini が担当する
    try:
        with ApiClient(configuration) as api_client:
            api = MessagingApi(api_client)
            
            # 特殊キーワード（スタート、気分、コンビニ、栄養士）の判定
            special_keywords = ["スタート", "気分:", "コンビニ:", "栄養士:"]
            if any(user_text.startswith(kw) for kw in special_keywords) or user_text == "スタート":
                handle_text(user_id, user_text, event.reply_token, api)
                return

            # それ以外のメッセージは Gemini に聞く
            # 332行目あたりにこれを追加
            genai.configure(api_key=GEMINI_API_KEY, transport='rest')
            model = genai.GenerativeModel("gemini-1.5-flash-latest")
            
            response = model.generate_content(user_text)
            ai_response = response.text

            # ボタンの設定
            from linebot.v3.messaging import QuickReply, QuickReplyItem, MessageAction
            quick_reply_buttons = QuickReply(
                items=[
                    QuickReplyItem(action=MessageAction(label="最初から", text="スタート")),
                    QuickReplyItem(action=MessageAction(label="ダイエット", text="ダイエットモード")),
                    QuickReplyItem(action=MessageAction(label="おすすめ", text="おすすめ教えて"))
                ]
            )

            # 返信
            api.reply_message(
                ReplyMessageRequest(
                    reply_token=event.reply_token,
                    messages=[
                        TextMessage(
                            text=ai_response,
                            quickReply=quick_reply_buttons
                        )
                    ]
                )
            )
    except Exception as e:
        logger.error(f"Error in handle_all_messages: {e}")
        # 万が一のエラー時の返信
        with ApiClient(configuration) as api_client:
            api = MessagingApi(api_client)
            api.reply_message(
                ReplyMessageRequest(
                    reply_token=event.reply_token,
                    messages=[TextMessage(text="少し時間が経ってからもう一度送ってみてね！")]
                )
            )
if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    app.run(host="0.0.0.0", port=port, debug=False)

