import threading


class ProviderKeyRotation:
    """Per-process cursors; a request keeps its key across retries and routes."""

    def __init__(self):
        self._lock = threading.Lock()
        self._cursors: dict[str, dict[tuple[str, ...], int]] = {}

    @staticmethod
    def _keys(provider: dict) -> tuple[str, ...]:
        values = (entry.get("key") if isinstance(entry, dict) else entry
                  for entry in provider.get("keys", []))
        return tuple(value for value in values if isinstance(value, str) and value.strip())

    def select(self, request, provider: dict | None, fallback: str, *, pinned: bool = False) -> str:
        if pinned or not provider or request is None:
            return fallback
        provider_id = provider["id"]
        with self._lock:
            selected = getattr(request.state, "provider_api_keys", None)
            if selected is not None and provider_id in selected:
                return selected[provider_id]
            if provider.get("key_rotation_enabled") is not True:
                return fallback
            keys = self._keys(provider)
            if len(keys) <= 1:
                api_key = keys[0] if keys else ""
            else:
                # Delayed fallback requests may still carry an older key list.
                cursors = self._cursors.setdefault(provider_id, {})
                cursor = cursors.get(keys, 0)
                api_key = keys[cursor]
                cursors[keys] = (cursor + 1) % len(keys)
            if selected is None:
                selected = {}
                request.state.provider_api_keys = selected
            selected[provider_id] = api_key
            return api_key

    def sync(self, providers: list[dict]) -> None:
        active_keys = {
            provider["id"]: self._keys(provider)
            for provider in providers
            if provider.get("key_rotation_enabled") is True and not provider.get("archived", False)
        }
        with self._lock:
            for provider_id, cursors in list(self._cursors.items()):
                keys = active_keys.get(provider_id)
                if keys in cursors:
                    self._cursors[provider_id] = {keys: cursors[keys]}
                else:
                    del self._cursors[provider_id]


provider_key_rotation = ProviderKeyRotation()
