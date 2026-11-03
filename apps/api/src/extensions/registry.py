"""Extension registry.

Lets separately installed packages add routers, models, Celery tasks and
hooks to the application without core knowing anything about them.

An extension declares a callable under the ``consentos.extensions`` entry
point group. ``discover_extensions()`` calls each one once, and the
callable uses the ``register_*`` helpers below. With nothing installed,
discovery does nothing.
"""

from __future__ import annotations

import importlib
import logging
from dataclasses import dataclass, field
from importlib.metadata import entry_points
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine
    from typing import Any

    from fastapi import APIRouter, FastAPI

    from src.services.auth_provider import AuthProvider

logger = logging.getLogger(__name__)

ENTRY_POINT_GROUP = "consentos.extensions"
DEFAULT_EDITION = "ce"


@dataclass
class OpenAPITag:
    """Metadata for a FastAPI OpenAPI tag."""

    name: str
    description: str


@dataclass
class RouterEntry:
    """A router registered by an extension."""

    router: APIRouter
    prefix: str = "/api/v1"
    tags: list[OpenAPITag] = field(default_factory=list)


@dataclass
class ExtensionRegistry:
    """Central registry for extension-contributed components.

    Extensions call the module-level helper functions (``register_router``,
    ``register_model_module``, etc.) which delegate to the singleton
    instance stored in ``_registry``.
    """

    routers: list[RouterEntry] = field(default_factory=list)
    model_modules: list[str] = field(default_factory=list)
    startup_hooks: list[Callable[[FastAPI], Coroutine[Any, Any, None]]] = field(
        default_factory=list,
    )
    config_enrichers: list[Callable] = field(default_factory=list)
    consent_record_hooks: list[Callable] = field(default_factory=list)
    pre_publish_checks: list[Callable] = field(default_factory=list)
    action_checks: list[Callable] = field(default_factory=list)
    post_publish_hooks: list[Callable] = field(default_factory=list)
    config_source_providers: list[Callable] = field(default_factory=list)
    auth_provider: AuthProvider | None = None
    task_modules: list[str] = field(default_factory=list)
    periodic_tasks: dict[str, dict[str, Any]] = field(default_factory=dict)
    edition: str = DEFAULT_EDITION

    # ------------------------------------------------------------------
    # Registration helpers
    # ------------------------------------------------------------------

    def add_router(
        self,
        router: APIRouter,
        *,
        prefix: str = "/api/v1",
        tags: list[OpenAPITag] | None = None,
    ) -> None:
        self.routers.append(RouterEntry(router=router, prefix=prefix, tags=tags or []))

    def add_model_module(self, module_path: str) -> None:
        self.model_modules.append(module_path)

    def add_startup_hook(
        self,
        hook: Callable[[FastAPI], Coroutine[Any, Any, None]],
    ) -> None:
        self.startup_hooks.append(hook)

    def add_config_enricher(self, enricher: Callable) -> None:
        self.config_enrichers.append(enricher)

    def add_consent_record_hook(self, hook: Callable) -> None:
        self.consent_record_hooks.append(hook)

    def add_pre_publish_check(self, check: Callable) -> None:
        self.pre_publish_checks.append(check)

    def add_post_publish_hook(self, hook: Callable) -> None:
        self.post_publish_hooks.append(hook)

    def add_config_source_provider(self, provider: Callable) -> None:
        self.config_source_providers.append(provider)

    def add_task_module(self, module_path: str) -> None:
        if module_path not in self.task_modules:
            self.task_modules.append(module_path)

    def add_periodic_task(self, name: str, task: str, schedule: Any) -> None:
        if name in self.periodic_tasks:
            raise RuntimeError(f"A periodic task named {name!r} is already registered.")
        self.periodic_tasks[name] = {"task": task, "schedule": schedule}

    def set_auth_provider(self, provider: AuthProvider) -> None:
        if self.auth_provider is not None:
            raise RuntimeError(
                "An auth provider is already registered; only one is allowed.",
            )
        self.auth_provider = provider

    # ------------------------------------------------------------------
    # Application wiring
    # ------------------------------------------------------------------

    def apply(self, app: FastAPI) -> None:
        """Mount all registered routers and tags onto *app*."""
        for entry in self.routers:
            # Inject OpenAPI tags
            for tag in entry.tags:
                existing = app.openapi_tags or []
                if not any(t["name"] == tag.name for t in existing):
                    existing.append(
                        {"name": tag.name, "description": tag.description},
                    )
                    app.openapi_tags = existing

            app.include_router(entry.router, prefix=entry.prefix)

        if self.routers:
            logger.info(
                "Registered %d extension router(s)",
                len(self.routers),
            )

        # Import model modules so SQLAlchemy picks them up
        for mod in self.model_modules:
            importlib.import_module(mod)

        if self.model_modules:
            logger.info(
                "Registered %d extension model module(s)",
                len(self.model_modules),
            )


# Singleton ------------------------------------------------------------------

_registry = ExtensionRegistry()


def get_registry() -> ExtensionRegistry:
    """Return the global extension registry."""
    return _registry


# Convenience module-level API -----------------------------------------------


def register_router(
    router: APIRouter,
    *,
    prefix: str = "/api/v1",
    tags: list[OpenAPITag] | None = None,
) -> None:
    """Register an API router to be mounted at startup."""
    _registry.add_router(router, prefix=prefix, tags=tags)


def register_model_module(module_path: str) -> None:
    """Register a dotted module path whose SQLAlchemy models should be imported."""
    _registry.add_model_module(module_path)


def register_startup_hook(
    hook: Callable[[FastAPI], Coroutine[Any, Any, None]],
) -> None:
    """Register an async callable to run during application startup."""
    _registry.add_startup_hook(hook)


def register_config_enricher(enricher: Callable) -> None:
    """Register a callable that enriches published config.

    The callable signature is ``async (site_id: UUID, db: AsyncSession, config: dict) -> None``.
    It should mutate *config* in-place to add extension-specific data.
    """
    _registry.add_config_enricher(enricher)


def register_consent_record_hook(hook: Callable) -> None:
    """Register a callable invoked after a consent record is persisted.

    The callable signature is ``async (db: AsyncSession, consent_record) -> None``.
    It is called from ``POST /api/v1/consent`` after the record has been
    flushed to the database. Typical uses: writing audit logs, firing
    webhooks.
    """
    _registry.add_consent_record_hook(hook)


def register_pre_publish_check(check: Callable) -> None:
    """Register a check that can stop a publish, bulk publish or rollback.

    The callable signature is
    ``async (db: AsyncSession, site_id: UUID, action: str, snapshot: dict) -> str | None``.
    ``action`` is ``"publish"``, ``"bulk_publish"`` or ``"rollback"`` and
    ``snapshot`` is what would go live. Return ``None`` to allow it, or a
    plain-language reason to block it. A blocked action changes nothing,
    and the reason is shown to the user and kept in the publish log.
    """
    _registry.add_pre_publish_check(check)


def register_action_check(check: Callable) -> None:
    """Register a check that can refuse an admin action.

    The callable signature is ``async (db: AsyncSession, ctx: ActionContext) -> str | None``
    (see ``src.services.action_checks``). Return ``None`` to allow the
    action, or a plain-language reason to refuse it with a 403.

    ``ctx.action`` is ``site.create``, ``site.write``, ``site_group.write``,
    ``org_config.write`` or ``scan.start``. Refused scheduled scans are
    skipped. Publishing uses ``register_pre_publish_check`` instead, and
    visitor-facing endpoints are never checked.
    """
    _registry.action_checks.append(check)


def register_post_publish_hook(hook: Callable) -> None:
    """Register a callable invoked after a revision goes live.

    The callable signature is
    ``async (db: AsyncSession, revision: SiteConfigRevision) -> None``.
    It runs for publishes, bulk publishes and rollbacks, inside the same
    transaction. A hook that raises is logged and its changes are rolled
    back, but the publish itself still goes ahead.
    """
    _registry.add_post_publish_hook(hook)


def register_config_source_provider(provider: Callable) -> None:
    """Register extra layers a site's config is built from.

    The callable signature is
    ``async (db: AsyncSession, site_id: UUID) -> list[dict]``, returning
    entries of ``{"kind": str, "id": str, "values": dict}``. They are
    recorded with each revision alongside the organisation and site
    group layers, so the admin UI prompts to publish when one of them
    changes. Use a ``kind`` unique to the extension.
    """
    _registry.add_config_source_provider(provider)


def register_auth_provider(provider: AuthProvider) -> None:
    """Register the authentication provider for this deployment.

    Only one provider may be registered, and it replaces the default
    ``PgAuthProvider``. If no provider is registered, the default is used.
    """
    _registry.set_auth_provider(provider)


def register_task_module(module_path: str) -> None:
    """Register a dotted module path whose Celery tasks the worker should load."""
    _registry.add_task_module(module_path)


def register_periodic_task(name: str, *, task: str, schedule: Any) -> None:
    """Add an entry to the Celery beat schedule.

    *task* is the registered Celery task name and *schedule* any Celery
    schedule, such as a ``crontab``. Names must be unique.
    """
    _registry.add_periodic_task(name, task, schedule)


def register_edition(label: str) -> None:
    """Set the edition label reported by ``/health`` and telemetry."""
    _registry.edition = label


# Discovery ------------------------------------------------------------------

_discovered = False


def discover_extensions() -> None:
    """Call every installed extension's registration callable, once.

    Both the API and the Celery worker call this, so repeat calls are
    no-ops. An extension that fails to load raises rather than leaving
    the application half-registered.
    """
    global _discovered
    if _discovered:
        return
    _discovered = True

    for entry_point in entry_points(group=ENTRY_POINT_GROUP):
        register = entry_point.load()
        register()
        logger.info("Loaded extension %s", entry_point.name)
