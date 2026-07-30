"""Tests for the scope router.

Routing is heuristic, so the only real defence is breadth: a labelled corpus of
questions a developer might plausibly ask. A regression here is not a crash —
it is a general question that suddenly costs a project scan, or a project
question answered with "I cannot see your code". Both are silent.

The corpus is deliberately adversarial in places: questions that mix signals,
questions about Python-the-language versus Python-in-this-project, and
identifiers that look like prose.
"""

from __future__ import annotations

import pytest

from vibewithai.capabilities import ScopePolicy
from vibewithai.prompts import TASKS, task_for
from vibewithai.routing import Scope, ScopeDecision, route

ASK = task_for("ask")

#: Symbols a realistic project might export. Used for the Tier 2 tests.
SYMBOLS = frozenset(
    {
        "scan_project",
        "AuthManager",
        "CredentialStore",
        "build_context",
        "ProviderSpec",
        "run_analysis",
        "DiskCache",
        "authenticate",
        "routing",
        "scanner",
        "capabilities",
        "OpenAICompatibleProvider",
    }
)


# --------------------------------------------------------------------------- #
# The corpus
# --------------------------------------------------------------------------- #

GENERAL_QUESTIONS = [
    "What is Python?",
    "What is OCI?",
    "What's Kubernetes?",
    "Explain Kubernetes.",
    "Explain Docker networking",
    "What is a decorator",
    "What are metaclasses",
    "Describe the GIL",
    "Define idempotency",
    "Tell me about gRPC",
    "When should I use asyncio?",
    "When should I use a dataclass",
    "Difference between a list and a tuple",
    "What is the difference between TCP and UDP",
    "Compare REST and GraphQL",
    "Pros and cons of microservices",
    "How do generators work?",
    "How does garbage collection work",
    "What is dependency injection",
    "Explain the observer pattern",
]

PROJECT_QUESTIONS = [
    "Explain this project",
    "What does this codebase do?",
    "Where is authentication implemented?",
    "Where are the tests?",
    "Why is login failing?",
    "Why isn't my config being read?",
    "Find dead code",
    "Find unused imports",
    "List all the API endpoints",
    "Show me the database models",
    "What calls the cache layer?",
    "Who calls this function",
    "Is my error handling correct?",
    "Can we improve it?",
    "How is authentication handled here?",
    "Refactor the provider layer",
    "Are there duplicate implementations",
    "What does src/app.py do?",
    "Explain vibewithai.core.cache",
    "Improve the error messages in my CLI",
]


class TestGeneralQuestions:
    @pytest.mark.parametrize("question", GENERAL_QUESTIONS)
    def test_general_knowledge_skips_the_project(self, question):
        decision = route(question, task=ASK)
        assert decision.scope is Scope.GENERAL, f"{question!r} → {decision.reason}"

    @pytest.mark.parametrize("question", GENERAL_QUESTIONS)
    def test_general_routing_is_confident(self, question):
        # A low-confidence GENERAL would be worse than none: it means the router
        # is guessing about skipping the scan.
        assert route(question, task=ASK).confidence >= 0.7


class TestProjectQuestions:
    @pytest.mark.parametrize("question", PROJECT_QUESTIONS)
    def test_questions_about_the_code_scan_the_project(self, question):
        decision = route(question, task=ASK, symbols=SYMBOLS)
        assert decision.scope is Scope.PROJECT, f"{question!r} → {decision.reason}"


class TestSignals:
    def test_a_deictic_beats_a_definitional_opener(self):
        # "Explain X" is definitional; "explain THIS project" is not.
        assert route("Explain Kubernetes", task=ASK).scope is Scope.GENERAL
        assert route("Explain this project", task=ASK).scope is Scope.PROJECT

    def test_a_file_path_is_decisive(self):
        decision = route("What is src/app.py", task=ASK)
        assert decision.scope is Scope.PROJECT
        assert decision.confidence == 1.0

    @pytest.mark.parametrize(
        "question",
        [
            "How does scan_project work?",
            "What does build_context do",
            "Explain AuthManager",
        ],
    )
    def test_a_code_identifier_outweighs_definitional_phrasing(self, question):
        # snake_case and CamelCase are near-absent from ordinary prose, so they
        # are strong evidence the subject is code that exists.
        assert route(question, task=ASK, symbols=SYMBOLS).scope is Scope.PROJECT

    def test_an_unknown_identifier_still_leans_project(self):
        # Better to scan and find nothing than to answer about code we never read.
        assert route("How does frobnicate_widget work?", task=ASK).scope is Scope.PROJECT

    def test_reasons_are_human_readable(self):
        for question in ("What is Python?", "Where is auth?"):
            reason = route(question, task=ASK).reason
            assert (reason and reason[0].islower()) or reason[0].isupper()
            assert len(reason) > 10


class TestTierZero:
    def test_an_explicit_target_settles_it(self):
        decision = route("What is Python?", task=ASK, target="src/app.py")
        assert decision.scope is Scope.FILE
        assert decision.tier == 0
        assert decision.confidence == 1.0

    def test_a_diff_request_settles_it(self):
        decision = route("anything", task=ASK, diff=True)
        assert decision.scope is Scope.DIFF
        assert decision.tier == 0

    def test_an_always_project_task_ignores_the_question(self):
        # `security()` is meaningless without the project, whatever was typed.
        decision = route("What is Python?", task=task_for("security"))
        assert decision.scope is Scope.PROJECT
        assert decision.tier == 0

    def test_an_always_general_task_never_scans(self):
        decision = route("Explain this project", task=task_for("ask_general"))
        assert decision.scope is Scope.GENERAL
        assert decision.tier == 0

    def test_no_question_assumes_the_project(self):
        for empty in (None, "", "   "):
            assert route(empty, task=ASK).scope is Scope.PROJECT


class TestTierTwo:
    def test_a_named_project_symbol_forces_project(self):
        decision = route("How does scan_project work?", task=ASK, symbols=SYMBOLS)
        assert decision.scope is Scope.PROJECT
        assert decision.tier == 2
        assert "scan_project" in decision.reason

    def test_general_phrasing_with_no_matching_symbol_becomes_general(self):
        # Tier 2 must be able to decide *both* ways. A tier that only ever
        # confirms PROJECT changes nothing and is pure cost.
        # Mixed signals — a definitional opener, a CamelCase product name and a
        # project-ish noun — so tier 1 cannot decide. Tier 2 finds no matching
        # symbol and settles it.
        decision = route("Explain GraphQL schema design", task=ASK, symbols=SYMBOLS)
        assert decision.scope is Scope.GENERAL
        assert decision.tier == 2

    def test_ordinary_words_that_happen_to_be_symbols_are_not_evidence(self):
        # A project with a module named `project` must not make every sentence
        # containing "project" look project-specific.
        noisy = frozenset({"project", "explain", "check", "code", "data"})
        assert route("Explain Kubernetes", task=ASK, symbols=noisy).scope is Scope.GENERAL

    def test_short_symbols_are_not_evidence(self):
        assert (
            route("What is io?", task=ASK, symbols=frozenset({"io", "os"})).scope is Scope.GENERAL
        )

    def test_omitting_symbols_never_raises(self):
        assert route("Something ambiguous", task=ASK, symbols=None).scope is Scope.PROJECT


class TestAmbiguityBiasesTowardsProject:
    def test_the_default_is_project_not_general(self):
        # The failure modes are asymmetric: a general question answered with
        # project context is wasteful; a project question answered without it
        # returns "I cannot see your code".
        decision = route("Thoughts?", task=ASK)
        assert decision.scope is Scope.PROJECT

    def test_ambiguous_decisions_report_low_confidence(self):
        assert route("Thoughts?", task=ASK).confidence <= 0.6


class TestScopeEnum:
    def test_implemented_scopes_are_usable(self):
        for scope in (Scope.GENERAL, Scope.PROJECT, Scope.FILE, Scope.DIFF):
            assert scope.implemented

    def test_reserved_scopes_are_declared_but_not_implemented(self):
        # They exist so the enum is stable across releases.
        for scope in (Scope.MODULE, Scope.PACKAGE, Scope.SELECTION):
            assert not scope.implemented

    def test_only_general_avoids_the_project(self):
        assert not Scope.GENERAL.needs_project
        for scope in (Scope.PROJECT, Scope.FILE, Scope.DIFF):
            assert scope.needs_project


class TestDecisionSerialisation:
    def test_to_dict_is_json_ready(self):
        import json

        payload = route("What is Python?", task=ASK).to_dict()
        assert json.loads(json.dumps(payload))["scope"] == "general"
        assert set(payload) == {"scope", "confidence", "reason", "tier"}

    def test_confidence_is_bounded(self):
        for question in [*GENERAL_QUESTIONS, *PROJECT_QUESTIONS]:
            decision = route(question, task=ASK, symbols=SYMBOLS)
            assert 0.0 <= decision.confidence <= 1.0


class TestTaskPolicies:
    def test_only_ask_and_chat_infer_their_scope(self):
        inferred = {n for n, s in TASKS.items() if s.scope_policy is ScopePolicy.INFERRED}
        assert inferred == {"ask", "chat"}

    def test_every_task_routes_to_an_implemented_scope(self):
        for name, spec in TASKS.items():
            decision = route("Explain this", task=spec)
            assert decision.scope.implemented, name

    def test_ask_general_exists_and_needs_no_project(self):
        spec = task_for("ask_general")
        assert spec.scope_policy is ScopePolicy.ALWAYS_GENERAL
        assert not spec.capabilities.needs_project


class TestCorpusHealth:
    def test_the_corpus_covers_both_outcomes_substantially(self):
        assert len(GENERAL_QUESTIONS) >= 20
        assert len(PROJECT_QUESTIONS) >= 20

    def test_no_question_appears_in_both_halves(self):
        assert not set(GENERAL_QUESTIONS) & set(PROJECT_QUESTIONS)

    def test_overall_accuracy_is_total(self):
        # Reported as a single number so a partial regression is obvious in the
        # failure message rather than one parametrised case among forty.
        wrong = [
            (q, expected)
            for questions, expected in (
                (GENERAL_QUESTIONS, Scope.GENERAL),
                (PROJECT_QUESTIONS, Scope.PROJECT),
            )
            for q in questions
            if route(q, task=ASK, symbols=SYMBOLS).scope is not expected
        ]
        total = len(GENERAL_QUESTIONS) + len(PROJECT_QUESTIONS)
        assert not wrong, f"{len(wrong)}/{total} misrouted: {wrong}"


class TestDecisionType:
    def test_is_immutable(self):
        decision = ScopeDecision(Scope.GENERAL, 1.0, "because")
        with pytest.raises(AttributeError):
            decision.scope = Scope.PROJECT  # type: ignore[misc]
