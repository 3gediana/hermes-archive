"""Keep Telegram inline prompts profile-aware under multiplexing.

Hermes loads the bundled Telegram adapter through a profile-scoped deferred
module.  In multiplex mode the secondary adapter's ``_message_handler`` is a
closure, so its callback authorization method cannot inspect
``handler.__self__`` and falls back to the process environment.  The gateway
already installs a profile-bound ``_authorization_check`` on each adapter;
this plugin makes all created Telegram adapter instances use that callback.

The bridge changes only callback authorization.  It does not change any
allowlist, approval state, command policy, or bot credential.
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional
from weakref import WeakSet

from gateway.platform_registry import platform_registry


_METHOD_NAME = "_is_callback_user_authorized"
_INSTANCE_MARKER = "_hermes_profile_aware_telegram_callback_auth_v1"
_INSTANCE_ORIGINAL = "_hermes_original_callback_auth_v1"
_INSTANCE_PROFILE_HOME = "_hermes_callback_profile_home_v1"
_FACTORY_MARKER = "_hermes_profile_aware_telegram_factory_v1"
_FACTORY_ORIGINAL = "_hermes_original_create_adapter_v1"
_PATCHED_ADAPTERS: WeakSet[Any] = WeakSet()


@contextmanager
def _profile_scope(profile_home: Optional[Path]) -> Iterator[None]:
    """Enter the gateway's canonical profile scope when available."""
    if profile_home is None:
        yield
        return
    try:
        from gateway.run import _profile_runtime_scope
    except Exception:
        # Standalone tests or a non-gateway CLI may not expose the gateway
        # helper. The bound callback still remains the authority; this fallback
        # only preserves the original call shape outside a running gateway.
        yield
        return
    # Keep exceptions raised by the authorization callback outside this import
    # fallback. Swallowing an exception thrown from inside ``yield`` would make
    # contextlib.contextmanager attempt a second yield and mask the real result.
    with _profile_runtime_scope(profile_home):
        yield


def _normalize_chat_type(chat_type: Optional[str], thread_id: Optional[str]) -> str:
    normalized = str(chat_type or "dm").strip().lower() or "dm"
    if normalized == "private":
        return "dm"
    if normalized == "supergroup":
        return "forum" if thread_id is not None else "group"
    return normalized


def _patch_adapter(adapter: Any) -> None:
    """Patch one concrete adapter instance after its factory creates it."""
    if getattr(adapter, _INSTANCE_MARKER, False):
        return
    original = getattr(adapter, _METHOD_NAME, None)
    if not callable(original):
        return

    def profile_aware_callback_auth(
        user_id: str,
        *,
        chat_id: Optional[str] = None,
        chat_type: Optional[str] = None,
        thread_id: Optional[str] = None,
        user_name: Optional[str] = None,
    ) -> bool:
        """Use the owning adapter's Profile-aware auth callback."""
        normalized_user_id = str(user_id or "").strip()
        if not normalized_user_id:
            return False

        auth_check = getattr(adapter, "_authorization_check", None)
        if callable(auth_check):
            normalized_chat_type = _normalize_chat_type(chat_type, thread_id)
            normalized_chat_id = str(chat_id or normalized_user_id)
            try:
                # GatewayRunner captures the owning profile in this callback.
                # Calling it directly avoids the secondary profile's closure
                # handler and therefore avoids process-global env fallback.
                with _profile_scope(getattr(adapter, _INSTANCE_PROFILE_HOME, None)):
                    return bool(
                        auth_check(
                            normalized_user_id,
                            normalized_chat_type,
                            normalized_chat_id,
                        )
                    )
            except Exception:
                # A configured callback is authoritative. Never fall through
                # to another profile's process environment after an error.
                return False

        # Before the gateway wires the callback, preserve the adapter's
        # original behavior exactly.
        return bool(
            original(
                normalized_user_id,
                chat_id=chat_id,
                chat_type=chat_type,
                thread_id=thread_id,
                user_name=user_name,
            )
        )

    try:
        from hermes_constants import get_hermes_home

        setattr(adapter, _INSTANCE_PROFILE_HOME, Path(get_hermes_home()))
    except Exception:
        setattr(adapter, _INSTANCE_PROFILE_HOME, None)
    setattr(adapter, _INSTANCE_ORIGINAL, original)
    setattr(adapter, _METHOD_NAME, profile_aware_callback_auth)
    setattr(adapter, _INSTANCE_MARKER, True)
    try:
        _PATCHED_ADAPTERS.add(adapter)
    except TypeError:
        # Test doubles may be unhashable; the instance patch itself remains
        # valid and unload simply cannot restore that non-production double.
        pass


def _restore_adapter(adapter: Any) -> None:
    if not getattr(adapter, _INSTANCE_MARKER, False):
        return
    original = getattr(adapter, _INSTANCE_ORIGINAL, None)
    if callable(original):
        setattr(adapter, _METHOD_NAME, original)
    for attr in (_INSTANCE_MARKER, _INSTANCE_ORIGINAL, _INSTANCE_PROFILE_HOME):
        try:
            delattr(adapter, attr)
        except AttributeError:
            pass


def _install_factory_bridge() -> None:
    current = getattr(platform_registry, "create_adapter")
    if getattr(current, _FACTORY_MARKER, False):
        return

    original = current

    def profile_aware_create_adapter(name: str, config: Any) -> Any:
        adapter = original(name, config)
        if str(name or "").strip().lower() == "telegram" and adapter is not None:
            _patch_adapter(adapter)
        return adapter

    setattr(profile_aware_create_adapter, _FACTORY_ORIGINAL, original)
    setattr(profile_aware_create_adapter, _FACTORY_MARKER, True)
    setattr(platform_registry, "create_adapter", profile_aware_create_adapter)


def _restore_factory_bridge() -> None:
    current = getattr(platform_registry, "create_adapter", None)
    if getattr(current, _FACTORY_MARKER, False):
        original = getattr(current, _FACTORY_ORIGINAL, None)
        if original is not None:
            setattr(platform_registry, "create_adapter", original)
    for adapter in list(_PATCHED_ADAPTERS):
        _restore_adapter(adapter)
    _PATCHED_ADAPTERS.clear()


def register(ctx) -> None:
    """Install the process-local factory bridge and make it unloadable."""
    _install_factory_bridge()
    on_unload = getattr(ctx, "on_unload", None)
    if callable(on_unload):
        on_unload(_restore_factory_bridge)
