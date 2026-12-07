"""Mobile API route blueprints.

Each module exposes a ``build_*_blueprint`` factory so every app instance
gets independent, injectable views (no module-global request state).
"""

from rex.mobile_api.routes.attachments import build_attachments_blueprint
from rex.mobile_api.routes.audit_history import build_audit_history_blueprint
from rex.mobile_api.routes.auth import build_auth_blueprint
from rex.mobile_api.routes.chat import build_chat_blueprint
from rex.mobile_api.routes.device_capabilities import build_device_capabilities_blueprint
from rex.mobile_api.routes.home import build_home_blueprint
from rex.mobile_api.routes.notifications import build_notifications_blueprint
from rex.mobile_api.routes.pairing import build_pairing_blueprint
from rex.mobile_api.routes.reminders import build_reminders_blueprint
from rex.mobile_api.routes.settings import build_settings_blueprint
from rex.mobile_api.routes.status import build_status_blueprint
from rex.mobile_api.routes.strong_auth import build_strong_auth_blueprint
from rex.mobile_api.routes.tasks import build_tasks_blueprint
from rex.mobile_api.routes.voice import build_voice_blueprint
from rex.mobile_api.routes.workflows import build_workflows_blueprint

__all__ = [
    "build_attachments_blueprint",
    "build_audit_history_blueprint",
    "build_auth_blueprint",
    "build_chat_blueprint",
    "build_device_capabilities_blueprint",
    "build_home_blueprint",
    "build_notifications_blueprint",
    "build_pairing_blueprint",
    "build_reminders_blueprint",
    "build_tasks_blueprint",
    "build_settings_blueprint",
    "build_status_blueprint",
    "build_strong_auth_blueprint",
    "build_voice_blueprint",
    "build_workflows_blueprint",
]
