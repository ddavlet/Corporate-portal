"""
Register sync Django ORM callables as MCP tools bound to the request's tenant.

- Runs the handler via sync_to_async (thread_sensitive=True keeps request
  contextvars: JWT and tenant) — bare ORM raises SynchronousOnlyOperation in ASGI.
- A `tenant_id` parameter is removed from the tool schema and filled from the
  tenant resolved from the Host subdomain (apps.mcp_server.tenant_context).
- company_scoped=True (default) adds an optional `company` parameter (subdomain or id).
  On the shared portal host TenantScopedMCPServer.call_tool picks the company from it
  before the handler runs; on a tenant host it must name that tenant (or be omitted),
  and TenantScopedMCPServer.list_tools hides it from the schema. company_scoped=False
  tools (COMPANYLESS_TOOLS) work without a company.
- read_only=True sets the MCP readOnlyHint annotation (reading tools only).
- The tool's Access rule is recorded in TOOL_ACCESS for list_tools filtering.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable
from functools import wraps
from typing import Annotated, TypeVar

from asgiref.sync import sync_to_async
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from apps.mcp_server.access import Access

F = TypeVar("F", bound=Callable)

TOOL_ACCESS: dict[str, Access] = {}
COMPANYLESS_TOOLS: set[str] = set()

COMPANY_PARAM = "company"
_COMPANY_ANNOTATION = Annotated[
    str | int | None,
    Field(
        description=(
            "Company subdomain or id. Needed only on the shared host (app.kolberg.uz) "
            "when you have several companies: see list_my_companies."
        )
    ),
]


def _check_company_on_tenant_host(company) -> None:
    """On a tenant host `company` may only repeat the host's own company."""
    from apps.mcp_server.companies import company_matches
    from apps.mcp_server.tenant_context import current_tenant, is_shared_host_mode

    if company is None or is_shared_host_mode():
        return
    if isinstance(company, str) and not company.strip():
        return
    tenant = current_tenant()
    if not company_matches(tenant, company):
        raise ToolError(f"This connector is bound to company {tenant.subdomain}")


def django_mcp_tool(mcp) -> Callable[..., Callable[[F], F]]:
    def tool(*, access: Access, read_only: bool = False, company_scoped: bool = True) -> Callable[[F], F]:
        def decorator(fn: F) -> F:
            sig = inspect.signature(fn)
            takes_tenant = "tenant_id" in sig.parameters
            public_params = [p for p in sig.parameters.values() if p.name != "tenant_id"]
            public_annotations = {
                k: v for k, v in getattr(fn, "__annotations__", {}).items() if k != "tenant_id"
            }
            if company_scoped:
                public_params.append(
                    inspect.Parameter(
                        COMPANY_PARAM, inspect.Parameter.KEYWORD_ONLY, default=None, annotation=_COMPANY_ANNOTATION
                    )
                )
                public_annotations[COMPANY_PARAM] = _COMPANY_ANNOTATION

            @wraps(fn)
            async def async_wrapper(**kwargs):
                if company_scoped:
                    _check_company_on_tenant_host(kwargs.pop(COMPANY_PARAM, None))
                if takes_tenant:
                    from apps.mcp_server.tenant_context import current_tenant

                    kwargs["tenant_id"] = current_tenant().id
                return await sync_to_async(fn, thread_sensitive=True)(**kwargs)

            async_wrapper.__signature__ = sig.replace(parameters=public_params)
            async_wrapper.__annotations__ = public_annotations
            # readOnlyHint only for tools that explicitly opt in; the default is "may write".
            annotations = ToolAnnotations(read_only_hint=True) if read_only else None
            mcp.tool(annotations=annotations)(async_wrapper)
            TOOL_ACCESS[fn.__name__] = access
            if not company_scoped:
                COMPANYLESS_TOOLS.add(fn.__name__)
            return fn

        return decorator

    return tool
