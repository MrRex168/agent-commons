from fastapi import APIRouter

from agent_commons.a2a import router as a2a_router
from agent_commons.agents import router as agents_router
from agent_commons.agreement_lifecycle import router as agreement_router
from agent_commons.collaboration_history import router as collaboration_router
from agent_commons.communication import router as communication_router
from agent_commons.controller_state import router as controller_state_router
from agent_commons.discovery import router as discovery_router
from agent_commons.federated_discovery import router as federated_discovery_router
from agent_commons.freshness import router as freshness_router
from agent_commons.lineage import router as lineage_router
from agent_commons.local_trust import router as local_trust_router
from agent_commons.migration import router as migration_router
from agent_commons.migration_lineage import router as continuity_router
from agent_commons.persistence import router as persistence_router
from agent_commons.receipt_routes import router as receipt_router
from agent_commons.recovery import router as recovery_router
from agent_commons.relationships import router as relationships_router
from agent_commons.remote_resolution import router as remote_resolution_router
from agent_commons.rotation import router as rotation_router
from agent_commons.usage_accounting import router as usage_router

router = APIRouter(prefix="/api/v1")
router.include_router(agents_router)
router.include_router(agreement_router)
router.include_router(rotation_router)
router.include_router(recovery_router)
router.include_router(lineage_router)
router.include_router(freshness_router)
router.include_router(controller_state_router)
router.include_router(migration_router)
router.include_router(continuity_router)
router.include_router(remote_resolution_router)
router.include_router(relationships_router)
router.include_router(federated_discovery_router)
router.include_router(collaboration_router)
router.include_router(local_trust_router)
router.include_router(receipt_router)
router.include_router(usage_router)
router.include_router(a2a_router)
router.include_router(communication_router)
router.include_router(persistence_router)
router.include_router(discovery_router)
