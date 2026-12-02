"""8B：共享图按次隔离身份，模型调用前确定性校验案件/范围/授权。"""
from agent_test_support import knowledge_definition

import asyncio
from workflow_test_helpers import tool_call

import pytest

from risk_platform.workflow.invocation import InvestigationInvocation
from risk_platform.workflow.knowledge_tool import KnowledgeSearchTool
from risk_platform.execution.contracts import KnowledgeExecutionContext
from risk_platform.knowledge.context_resolution import ContextResolutionResult
from risk_platform.knowledge.retrieval import DenseChildRetrievalResult
from risk_platform.knowledge.serving_contracts import RetrievalRouteSnapshot
from risk_platform.workflow.contracts import InitialPlanningInput, InvestigationPlan, InvestigationTask, UserQuery
from risk_platform.workflow.persistence.contracts import InvestigationRecord, RoundRecord
from risk_platform.workflow.runtime import InvestigationAccessError, InvestigationAction, InvestigationRuntimeContext, check_runtime


def make_runtime(planning_input, execution=None, *, actor="actor", investigation_id="I", round_id="R",
                 authorize_resource=lambda *_: True, authorize_knowledge=lambda *_: True, allow_unscoped=False):
    model_id = planning_input.monitoring_alert.model_id if planning_input.monitoring_alert else planning_input.user_query.model_id
    execution = execution or KnowledgeExecutionContext(actor_id=actor, index_profile="baseline-v1", scope={"model_id": model_id})
    return InvestigationRuntimeContext(
        investigation=InvestigationRecord(investigation_id=investigation_id, created_by="creator",
            planning_input=planning_input.model_copy(deep=True)),
        round=RoundRecord(investigation_id=investigation_id, round_id=round_id, round_number=1), actor_id=execution.actor_id, timeout_seconds=execution.timeout_seconds,
        authorize_resource=authorize_resource,
        tools=(KnowledgeSearchTool(execution, authorize_knowledge, allow_unscoped),))


def planning(model="M"):
    return InitialPlanningInput(user_query=UserQuery(query="调查异常", model_id=model),
                                 available_capabilities=["KNOWLEDGE_RETRIEVAL"])


@pytest.mark.parametrize("permission", [False, None, 1, "yes"])
def test_resource_authorization_requires_explicit_true(permission):
    with pytest.raises(InvestigationAccessError):
        check_runtime(make_runtime(planning(), authorize_resource=lambda *_: permission), InvestigationAction.CONTINUE)


def test_read_is_not_continue_and_policy_errors_do_not_leak():
    context = make_runtime(planning(), authorize_resource=lambda actor, action, resource: action == "investigation:read")
    check_runtime(context, InvestigationAction.READ)
    with pytest.raises(InvestigationAccessError):
        check_runtime(context, InvestigationAction.CONTINUE)
    def broken(*_):
        raise RuntimeError("secret-provider-body")
    with pytest.raises(InvestigationAccessError) as failure:
        check_runtime(make_runtime(planning(), authorize_resource=broken), InvestigationAction.READ)
    assert "secret" not in str(failure.value)


@pytest.mark.parametrize("scope", [{}, {"model_id": "other"}])
def test_case_model_requires_exact_scope(scope):
    execution = KnowledgeExecutionContext(actor_id="A", index_profile="baseline-v1", scope=scope)
    with pytest.raises(InvestigationAccessError):
        check_runtime(make_runtime(planning(), execution), InvestigationAction.CONTINUE)


def test_unscoped_case_requires_explicit_application_choice():
    with pytest.raises(InvestigationAccessError):
        check_runtime(make_runtime(planning(None)), InvestigationAction.READ)
    check_runtime(make_runtime(planning(None), allow_unscoped=True), InvestigationAction.READ)


@pytest.mark.parametrize("bad", ["missing", "scope", "source", "read-only"])
def test_invalid_runtime_never_calls_planning_or_query_model(bad):
    class Agent:
        def initial_plan(self, *_):
            pytest.fail("无权限/错范围不应调用规划模型")
    source = planning()
    context = make_runtime(source)
    if bad == "missing":
        context = None
    elif bad == "scope":
        context = make_runtime(source, KnowledgeExecutionContext(actor_id="A", index_profile="baseline-v1"))
    elif bad == "source":
        source = planning("other")
    else:
        context = make_runtime(source, authorize_resource=lambda _, action, __: action == "investigation:read")
    with pytest.raises(InvestigationAccessError):
        check_runtime(context, InvestigationAction.CONTINUE, source)


def test_revoked_permission_blocks_next_step():
    permission = {"allowed": True}
    source = planning()
    runtime = make_runtime(source, authorize_resource=lambda *_: permission["allowed"])
    check_runtime(runtime, InvestigationAction.CONTINUE, source)
    permission["allowed"] = False
    with pytest.raises(InvestigationAccessError):
        check_runtime(runtime, InvestigationAction.CONTINUE, source)
