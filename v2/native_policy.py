"""Host policy methods that keep adapter validation and error semantics."""

from qq_v2_sdk.api.reads import page_cursor, page_limit, segment

from .errors import not_ready
from .protocol import RequestSpec

__all__ = ("NativeHostPolicy",)


class NativeHostPolicy:
    @property
    def http(self):
        return self._client._state.http

    @property
    def identity(self):
        return self._client.identity

    @property
    def options(self):
        return self._options

    async def _native_read(self, path, *, params=None, json_body=None):
        self._check()
        http = self._client._state.http
        if http is None:
            raise not_ready()
        result = await http.request(RequestSpec(self._client.identity.robot.environment, "GET", path,
                                                params=params, json_body=json_body), before_send=self._check)
        self._check()
        return result.data

    async def get_group_announces(self, group_openid: str, cursor: str | None = None,
                                  limit: int | None = None) -> dict:
        """Read one group announcement page, preserving the official next_cursor."""
        params = {}
        if cursor is not None:
            params["cursor"] = page_cursor(cursor)
        if limit is not None:
            params["limit"] = page_limit(limit, 50)
        return await self._native_read(f"/v2/groups/{segment(group_openid)}/announces", params=params)
