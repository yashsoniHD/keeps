"""Apps connected to a user's notes (Claude): approve, list, disconnect.

All three need a Firebase session: neither a shortcut token nor a connector token may grant
or manage access."""
import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from services.auth_dep import require_firebase_user
from services.firebase import get_db
from services.mcp_oauth import InvalidRequest, create_code

router = APIRouter(tags=["connections"])


class ApproveRequest(BaseModel):
    request: str = Field(max_length=8000)  # opaque: built by /authorize, checked by create_code


@router.post("/connections/approve")
async def approve(body: ApproveRequest, user_id: str = Depends(require_firebase_user)):
    try:
        return {"redirect_url": await create_code(user_id, body.request)}
    except InvalidRequest:
        raise HTTPException(400, "This connection link isn't valid. Start again from Claude.")


@router.get("/connections")
async def list_connections(user_id: str = Depends(require_firebase_user)):
    out = []
    async for doc in get_db().collection("oauth_grants").where("user_id", "==", user_id).stream():
        d = doc.to_dict()
        if d["expires_at"] < time.time():
            await doc.reference.delete()
            continue
        out.append({"id": doc.id, "label": d["label"], "created_at": d["created_at"],
                    "last_used_at": d["last_used_at"]})
    return out


@router.delete("/connections/{connection_id}")
async def disconnect(connection_id: str, user_id: str = Depends(require_firebase_user)):
    ref = get_db().collection("oauth_grants").document(connection_id)
    snap = await ref.get()
    if not snap.exists or snap.to_dict().get("user_id") != user_id:
        raise HTTPException(404, "Connection not found")
    await ref.delete()
    return {"status": "disconnected"}
