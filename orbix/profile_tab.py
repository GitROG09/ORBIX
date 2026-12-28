from __future__ import annotations

import json
from uuid import UUID

from nicegui import ui

from orbix.database import ConversationAccess, ConversationAccessError, ProfileRepository
from orbix.profile_store import ProfileAccessError, TabProfileAccess, TabProfileFoundation


_PROFILE_KEY = "orbix.scoped.profile.v1"
_PROFILE_PREFIX = "orbix.scoped.profiles.v1."
_CONVERSATION_PREFIX = "orbix.scoped.conversation.v1."
_CONVERSATION_ACTIVE = "orbix.scoped.conversation.active.v1"
_DETACH_OPENER = f"""
    if (window.opener) {{
      for (const key of Object.keys(sessionStorage)) {{
        if (key === {json.dumps(_PROFILE_KEY)} || key.startsWith({json.dumps(_PROFILE_PREFIX)})
            || key.startsWith({json.dumps(_CONVERSATION_PREFIX)}) || key === {json.dumps(_CONVERSATION_ACTIVE)})
          sessionStorage.removeItem(key);
      }}
      window.opener = null;
    }}
"""


async def store_profile_access(store: TabProfileFoundation, access: TabProfileAccess) -> None:
    store.get_metadata(access)
    payload = json.dumps({
        "profile_id": access.profile_id, "token": access.token, "session_id": access.session_id,
    })
    result = await ui.run_javascript(f"""
        return (() => {{
          {_DETACH_OPENER}
          const previous = sessionStorage.getItem({json.dumps(_PROFILE_KEY)});
          if (previous !== null) {{
            try {{
              const prior = JSON.parse(previous);
              if (prior && typeof prior.profile_id === 'string') {{
                const key = {json.dumps(_PROFILE_PREFIX)} + prior.profile_id;
                if (sessionStorage.getItem(key) === null) sessionStorage.setItem(key, previous);
              }} else return false;
            }} catch (_) {{ return false; }}
          }}
          sessionStorage.setItem({json.dumps(_PROFILE_PREFIX + access.profile_id)}, {json.dumps(payload)});
          sessionStorage.setItem({json.dumps(_PROFILE_KEY)}, {json.dumps(payload)});
          return true;
        }})()
    """, timeout=10)
    if result is not True:
        raise RuntimeError("The browser could not store profile access in this tab.")


async def restore_profile_access(store: TabProfileFoundation) -> TabProfileAccess | None:
    payload = await ui.run_javascript(f"""
        return (() => {{
          {_DETACH_OPENER}
          const value = sessionStorage.getItem({json.dumps(_PROFILE_KEY)});
          if (value === null) return null;
          try {{ return JSON.parse(value); }} catch (_) {{ return {{invalid: true}}; }}
        }})()
    """, timeout=10)
    if payload is None:
        return None
    access = _parse_profile_access(payload)
    store.get_metadata(access)
    return access


def _parse_profile_access(payload: object) -> TabProfileAccess:
    if not isinstance(payload, dict) or set(payload) != {"profile_id", "token", "session_id"} or not all(
        isinstance(payload[key], str) for key in ("profile_id", "token", "session_id")
    ):
        raise ProfileAccessError("Stored profile access is invalid.")
    return TabProfileAccess(payload["profile_id"], payload["token"], payload["session_id"])


async def list_profile_accesses(store: TabProfileFoundation) -> tuple[list[TabProfileAccess], int]:
    payloads = await ui.run_javascript(f"""
        return (() => {{
          {_DETACH_OPENER}
          const entries = [];
          for (const key of Object.keys(sessionStorage)) {{
            if (key.startsWith({json.dumps(_PROFILE_PREFIX)})) {{
              try {{ entries.push([key, JSON.parse(sessionStorage.getItem(key))]); }}
              catch (_) {{ entries.push([key, null]); }}
            }}
          }}
          const current = sessionStorage.getItem({json.dumps(_PROFILE_KEY)});
          if (current !== null) {{
            try {{
              const profile = JSON.parse(current);
              const key = {json.dumps(_PROFILE_PREFIX)} + profile.profile_id;
              if (!entries.some(entry => entry[0] === key)) entries.push([key, profile]);
            }} catch (_) {{ entries.push([{json.dumps(_PROFILE_KEY)}, null]); }}
          }}
          return entries;
        }})()
    """, timeout=10)
    if not isinstance(payloads, list):
        raise ProfileAccessError("Stored profile access could not be read.")
    accesses: list[TabProfileAccess] = []
    invalid = 0
    for entry in payloads:
        try:
            if not isinstance(entry, list) or len(entry) != 2 or not isinstance(entry[0], str):
                raise ProfileAccessError("Stored profile access is invalid.")
            access = _parse_profile_access(entry[1])
            if entry[0] != _PROFILE_PREFIX + access.profile_id:
                raise ProfileAccessError("Stored profile access is invalid.")
            store.get_metadata(access)
        except ProfileAccessError:
            invalid += 1
            continue
        accesses.append(access)
    return accesses, invalid


async def select_profile_access(store: TabProfileFoundation, profile_id: str) -> TabProfileAccess:
    if not isinstance(profile_id, str) or not profile_id or len(profile_id) > 200:
        raise ProfileAccessError("Profile access is unavailable.")
    payload = await ui.run_javascript(f"""
        return (() => {{
          {_DETACH_OPENER}
          let value = sessionStorage.getItem({json.dumps(_PROFILE_PREFIX + profile_id)});
          if (value === null) value = sessionStorage.getItem({json.dumps(_PROFILE_KEY)});
          if (value === null) return null;
          try {{ return JSON.parse(value); }} catch (_) {{ return {{invalid: true}}; }}
        }})()
    """, timeout=10)
    access = _parse_profile_access(payload)
    if access.profile_id != profile_id:
        raise ProfileAccessError("Profile access is unavailable.")
    await store_profile_access(store, access)
    return access


async def clear_active_selection(*, discard_invalid: bool = False) -> None:
    result = await ui.run_javascript(f"""
        return (() => {{
          {_DETACH_OPENER}
          const previous = sessionStorage.getItem({json.dumps(_PROFILE_KEY)});
          if (previous !== null) {{
            try {{
              const prior = JSON.parse(previous);
              if (!prior || typeof prior.profile_id !== 'string') {{
                if (!{json.dumps(discard_invalid)}) return false;
              }} else {{
                const key = {json.dumps(_PROFILE_PREFIX)} + prior.profile_id;
                if (sessionStorage.getItem(key) === null) sessionStorage.setItem(key, previous);
              }}
            }} catch (_) {{ if (!{json.dumps(discard_invalid)}) return false; }}
          }}
          sessionStorage.removeItem({json.dumps(_PROFILE_KEY)});
          sessionStorage.removeItem("orbix.conversation.active.v1");
          sessionStorage.removeItem({json.dumps(_CONVERSATION_ACTIVE)});
          return true;
        }})()
    """, timeout=10)
    if result is not True:
        raise RuntimeError("The browser could not clear the active profile selection.")


async def store_conversation_access(repository: ProfileRepository, access: ConversationAccess) -> None:
    if repository._profile_access is None:
        raise ProfileAccessError("Scoped profile access is required.")
    repository.read_conversation(access)
    payload = json.dumps({
        "session_id": access.session_id, "profile_id": access.profile_id,
        "owner_id": access.owner_id, "token": access.token,
    })
    profile = repository._profile_access
    expected_profile = json.dumps({
        "profile_id": profile.profile_id, "token": profile.token, "session_id": profile.session_id,
    })
    result = await ui.run_javascript(f"""
        return (() => {{
          {_DETACH_OPENER}
          let selected;
          try {{ selected = JSON.parse(sessionStorage.getItem({json.dumps(_PROFILE_KEY)})); }}
          catch (_) {{ return false; }}
          const expected = {expected_profile};
          if (!selected || selected.profile_id !== expected.profile_id ||
              selected.token !== expected.token || selected.session_id !== expected.session_id) return false;
          sessionStorage.setItem({json.dumps(_CONVERSATION_PREFIX + access.session_id)}, {json.dumps(payload)});
          return true;
        }})()
    """, timeout=10)
    if result is not True:
        raise RuntimeError("The browser could not store conversation access in this tab.")


async def restore_conversation_access(
    repository: ProfileRepository, session_id: str,
) -> ConversationAccess | None:
    if repository._profile_access is None:
        raise ProfileAccessError("Scoped profile access is required.")
    try:
        if not isinstance(session_id, str) or str(UUID(session_id)) != session_id:
            raise ValueError
    except ValueError as error:
        raise ValueError("A valid conversation identifier is required.") from error
    payload = await ui.run_javascript(f"""
        return (() => {{
          {_DETACH_OPENER}
          const value = sessionStorage.getItem({json.dumps(_CONVERSATION_PREFIX + session_id)});
          if (value === null) return null;
          try {{ return JSON.parse(value); }} catch (_) {{ return {{invalid: true}}; }}
        }})()
    """, timeout=10)
    if payload is None:
        return None
    keys = {"session_id", "profile_id", "owner_id", "token"}
    if not isinstance(payload, dict) or set(payload) != keys or not all(
        isinstance(payload[key], str) for key in keys
    ) or payload["session_id"] != session_id:
        raise ConversationAccessError("Stored conversation access is invalid.")
    access = ConversationAccess(
        payload["session_id"], payload["profile_id"], payload["owner_id"], payload["token"],
    )
    repository.read_conversation(access)
    return access


async def list_conversation_accesses(
    repository: ProfileRepository,
) -> tuple[list[ConversationAccess], str | None, int]:
    if repository._profile_access is None:
        raise ProfileAccessError("Scoped profile access is required.")
    data = await ui.run_javascript(f"""
        return (() => {{
          {_DETACH_OPENER}
          return {{
            ids: Object.keys(sessionStorage).filter(key => key.startsWith({json.dumps(_CONVERSATION_PREFIX)}))
                .map(key => key.substring({len(_CONVERSATION_PREFIX)})),
            active: sessionStorage.getItem({json.dumps(_CONVERSATION_ACTIVE)})
          }};
        }})()
    """, timeout=10)
    if not isinstance(data, dict) or not isinstance(data.get("ids"), list):
        raise ConversationAccessError("Stored conversations could not be read.")
    accesses = []
    invalid = 0
    for session_id in data["ids"]:
        try:
            access = await restore_conversation_access(repository, session_id)
        except ProfileAccessError:
            continue
        except (ValueError, ConversationAccessError):
            invalid += 1
            continue
        if access is not None:
            accesses.append(access)
    repository.load_latest(repository._profile_access.profile_id)
    active = data.get("active")
    return accesses, active if isinstance(active, str) else None, invalid


async def select_conversation_access(repository: ProfileRepository, access: ConversationAccess) -> None:
    if repository._profile_access is None:
        raise ProfileAccessError("Scoped profile access is required.")
    repository.read_conversation(access)
    profile = repository._profile_access
    expected_profile = json.dumps({
        "profile_id": profile.profile_id, "token": profile.token, "session_id": profile.session_id,
    })
    result = await ui.run_javascript(f"""
        return (() => {{
          let selected;
          try {{ selected = JSON.parse(sessionStorage.getItem({json.dumps(_PROFILE_KEY)})); }}
          catch (_) {{ return false; }}
          const expected = {expected_profile};
          if (!selected || selected.profile_id !== expected.profile_id ||
              selected.token !== expected.token || selected.session_id !== expected.session_id) return false;
          sessionStorage.setItem({json.dumps(_CONVERSATION_ACTIVE)}, {json.dumps(access.session_id)});
          return true;
        }})()
    """, timeout=10)
    if result is not True:
        raise ProfileAccessError("The active profile changed.")


async def clear_tab_access() -> None:
    result = await ui.run_javascript(f"""
        return (() => {{
          for (const key of Object.keys(sessionStorage)) {{
            if (key === {json.dumps(_PROFILE_KEY)} || key.startsWith({json.dumps(_PROFILE_PREFIX)})
                || key.startsWith({json.dumps(_CONVERSATION_PREFIX)})
                || key === {json.dumps(_CONVERSATION_ACTIVE)})
              sessionStorage.removeItem(key);
          }}
          return true;
        }})()
    """, timeout=10)
    if result is not True:
        raise RuntimeError("The browser could not clear access from this tab.")


async def revoke_tab_access(store: TabProfileFoundation, access: TabProfileAccess) -> None:
    try:
        store.revoke(access)
    finally:
        await clear_tab_access()
