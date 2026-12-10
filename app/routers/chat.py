import json
from collections.abc import Iterator

from fastapi import APIRouter, Depends, HTTPException, Response, status
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import llm, ratelimit
from ..config import get_settings
from ..db import SessionLocal, get_db, utcnow
from ..models import Conversation, Message, User
from ..schemas import ConversationCreateIn, ConversationOut, MessageIn, MessageOut, RateLimitOut
from ..security import get_current_user

router = APIRouter(prefix="/api/chat", tags=["chat"])
settings = get_settings()


def _own_conversation(db: Session, user: User, conv_id: int) -> Conversation:
    conv = db.get(Conversation, conv_id)
    if not conv or conv.user_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Conversation not found")
    return conv


@router.get("/conversations", response_model=list[ConversationOut])
def list_conversations(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return db.scalars(select(Conversation).where(Conversation.user_id == user.id)
                      .order_by(Conversation.updated_at.desc())).all()


@router.post("/conversations", response_model=ConversationOut, status_code=201)
def create_conversation(body: ConversationCreateIn, user: User = Depends(get_current_user),
                        db: Session = Depends(get_db)):
    conv = Conversation(user_id=user.id, title=body.title)
    db.add(conv)
    db.commit()
    return conv


@router.delete("/conversations/{conv_id}", status_code=204)
def delete_conversation(conv_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    db.delete(_own_conversation(db, user, conv_id))
    db.commit()
    return Response(status_code=204)


@router.get("/conversations/{conv_id}/messages", response_model=list[MessageOut])
def list_messages(conv_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return _own_conversation(db, user, conv_id).messages


@router.get("/rate-limit", response_model=RateLimitOut)
def my_rate_limit(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return ratelimit.usage(db, user)


def _sse(obj: dict) -> str:
    return f"data: {json.dumps(obj, ensure_ascii=False)}\n\n"


@router.post(
    "/conversations/{conv_id}/messages",
    response_class=StreamingResponse,
    responses={200: {"content": {"text/event-stream": {}},
                     "description": 'Server-sent events: `{"delta": "..."}` chunks, then `{"done": true, "message_id": n}`'},
               429: {"description": "Rate limit reached"}},
)
def send_message(conv_id: int, body: MessageIn, user: User = Depends(get_current_user),
                 db: Session = Depends(get_db)):
    """Save the user's message and stream the assistant's reply."""
    conv = _own_conversation(db, user, conv_id)
    ratelimit.enforce(db, user)

    db.add(Message(conversation_id=conv.id, user_id=user.id, role="user", content=body.content))
    if conv.title == "New chat":
        conv.title = body.content[:60]
    conv.updated_at = utcnow()
    db.commit()

    history = db.scalars(select(Message).where(Message.conversation_id == conv.id)
                         .order_by(Message.id.desc()).limit(settings.chat_history_messages)).all()
    prompt = [{"role": "system", "content": settings.chat_system_prompt}] + \
             [{"role": m.role, "content": m.content} for m in reversed(history)]
    conv_id_, user_id_ = conv.id, user.id

    def generate() -> Iterator[str]:
        parts: list[str] = []
        error = None
        try:
            for chunk in llm.chat_streamer(prompt):
                parts.append(chunk)
                yield _sse({"delta": chunk})
        except Exception as exc:  # noqa: BLE001 - report any provider error to the client
            error = str(exc)
        finally:
            # Save whatever was produced, even if the client disconnected mid-stream.
            text = "".join(parts)
            msg_id = None
            if text:
                with SessionLocal() as s:
                    msg = Message(conversation_id=conv_id_, user_id=user_id_, role="assistant", content=text)
                    s.add(msg)
                    s.commit()
                    msg_id = msg.id
        if error:
            yield _sse({"error": error})
        else:
            yield _sse({"done": True, "message_id": msg_id})

    return StreamingResponse(generate(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
