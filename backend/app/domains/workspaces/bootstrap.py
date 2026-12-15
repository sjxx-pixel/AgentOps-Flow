import logging
import secrets
from sqlalchemy import select
from sqlalchemy.orm import Session
from app.core.config import Settings, installation_secret
from app.models import User, Workspace, WorkspaceMembership
from app.adapters.identity import password_hash
from app.core.context import AccessContext, Principal
from app.domains.audit import append
from app.models.base import new_id


def record_installation(session: Session, wid: str, operation: str) -> None:
    actor = session.scalars(
        select(User).where(
            User.workspace_id == wid,
            User.identity_provider == "machine",
            User.subject == "system-reconciler",
        )
    ).one()
    ctx = AccessContext(
        Principal(actor.id, wid, actor.display_name, machine=True),
        wid,
        "operator",
        new_id(),
    )
    append(session, ctx, operation, "workspace", wid)


def bootstrap(session: Session, settings: Settings) -> str:
    with session.begin():
        workspace = session.scalar(select(Workspace).where(Workspace.slug == "default"))
        if workspace is not None:
            # An operator may finish setup after the generated proof was exchanged.
            provided = settings.bootstrap_admin_password
            if provided and provided.get_secret_value():
                admin = session.scalar(
                    select(User).where(
                        User.workspace_id == workspace.id,
                        User.subject == settings.bootstrap_admin_subject,
                        User.identity_provider == "local",
                        User.password_hash == "consumed",
                    )
                )
                if admin:
                    admin.password_hash = password_hash(
                        provided.get_secret_value().encode()
                    )
                    record_installation(
                        session, workspace.id, "installation.password_setup"
                    )
            return workspace.id
        workspace = Workspace(slug="default", name="Default Workspace")
        session.add(workspace)
        session.flush()
        provided = settings.bootstrap_admin_password
        if provided and provided.get_secret_value():
            password = provided.get_secret_value().encode()
        else:
            path = settings.secret_key_file.parent / "bootstrap_admin_secret.txt"
            password = installation_secret(
                path, lambda: secrets.token_urlsafe(18).encode(), replace=True
            )
            logging.getLogger(__name__).warning(
                "Workspace %s bootstrap password file: %s", workspace.id, path.resolve()
            )
        for subject, provider, hashed, role in (
            (
                settings.bootstrap_admin_subject,
                "local",
                password_hash(password)
                if provided and provided.get_secret_value()
                else "bootstrap:" + password_hash(password),
                "admin",
            ),
            ("system-reconciler", "machine", None, "operator"),
        ):
            user = User(
                subject=subject,
                display_name=subject,
                password_hash=hashed,
                identity_provider=provider,
                enabled=True,
                workspace_id=workspace.id,
            )
            session.add(user)
            session.flush()
            session.add(
                WorkspaceMembership(
                    workspace_id=workspace.id, user_id=user.id, role=role
                )
            )
        record_installation(session, workspace.id, "installation.bootstrap")
        return workspace.id
