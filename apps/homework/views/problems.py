import json
from typing import TYPE_CHECKING, ClassVar

from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db.models import Q
from django.forms import inlineformset_factory

# HttpResponseBase: View.as_view() reads cls.dispatch.__annotations__ at class-definition
# time, forcing PEP 649's deferred evaluation to resolve dispatch()'s return annotation
# immediately, so it must be a real import here, not TYPE_CHECKING-only (see assignments.py).
from django.http import (
    Http404,
    HttpResponseBadRequest,
    HttpResponseBase,
    JsonResponse,
)
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.http import require_POST
from django.views.generic import (
    CreateView,
    DetailView,
    UpdateView,
    View,
)

from ..forms import (
    ProblemBlockForm,
    ProblemForm,
    ProblemSourceFileForm,
)
from ..lean_runner import (
    assemble_lean_submission_source,
    build_lean_run_response,
    grade_lean_submission,
    run_lean_process,
)
from ..models import (
    Assignment,
    LeanSourceFile,
    Problem,
    ProblemBlock,
    ProblemSourceFile,
    Submission,
)
from ..selectors import accessible_problems, editable_courses, editable_problems
from .mixins import FormsetMixin, ResolvedObjectMixin

if TYPE_CHECKING:
    from django.db.models import QuerySet
    from django.http import HttpResponse

ProblemFormSet = inlineformset_factory(
    Assignment,
    Problem,
    form=ProblemForm,
    extra=1,
    can_delete=True,
    fields=[
        "title",
        "required_code",
        "grading_stub",
        "points",
        "order",
    ],
)

ProblemBlockFormSet = inlineformset_factory(
    Problem,
    ProblemBlock,
    form=ProblemBlockForm,
    extra=1,
    can_delete=True,
    fields=["block_type", "content", "order"],
)

ProblemSourceFileFormSet = inlineformset_factory(
    Problem,
    ProblemSourceFile,
    form=ProblemSourceFileForm,
    extra=1,
    can_delete=True,
    fields=["file", "visible"],
)


def attachable_source_files(user, assignment) -> QuerySet[LeanSourceFile]:
    """Files an editor may attach to a problem: their own library, plus anything already
    attached somewhere in this assignment (e.g. a colleague's file carried over by a
    course renewal)."""
    return (
        LeanSourceFile.objects.filter(
            Q(created_by=user) | Q(problem_links__problem__assignment=assignment)
        )
        .distinct()
        .order_by("title")
    )


def hidden_here_visible_elsewhere(problem) -> list[dict]:
    """Files hidden on ``problem`` but visible on another problem of the same assignment.
    Students can open the other problem, so hiding the file here hides nothing."""
    hidden_ids = problem.source_file_links.filter(visible=False).values_list(
        "file_id", flat=True
    )
    elsewhere = (
        ProblemSourceFile.objects.filter(
            problem__assignment=problem.assignment,
            visible=True,
            file_id__in=hidden_ids,
        )
        .exclude(problem=problem)
        .select_related("file", "problem")
    )
    return [
        {"file": link.file, "problem": link.problem.display_name} for link in elsewhere
    ]


class _ProblemFormsetsMixin(FormsetMixin):
    formset_classes: ClassVar = {
        "block_formset": ProblemBlockFormSet,
        "source_file_formset": ProblemSourceFileFormSet,
    }

    # Not return-typed: like FormsetMixin, this mixin only gets request/_assignment from the
    # concrete view it's combined with.
    def get_formset_kwargs(self, name):
        if name == "source_file_formset":
            return {
                "form_kwargs": {
                    "file_queryset": attachable_source_files(
                        self.request.user, self._assignment()
                    )
                }
            }
        return {}


def _problem_by_number(problem_queryset, kwargs) -> Problem:
    """Resolve a problem from nested URL kwargs (course_slug, assignment_slug, number).

    The URL number is the problem's 1-based position within its assignment; the queryset
    carries the caller's access filter, so an inaccessible problem 404s.
    """
    assignment = get_object_or_404(
        Assignment,
        course__slug=kwargs["course_slug"],
        slug=kwargs["assignment_slug"],
    )
    problems = list(problem_queryset.filter(assignment=assignment))
    number = kwargs["number"]
    if not 1 <= number <= len(problems):
        raise Http404("No such problem.")
    return problems[number - 1]


def build_problem_pager(number: int, total: int) -> dict | None:
    """Bottom-of-page nav for stepping between problems in an assignment.

    Shows a 3-wide window of problem numbers around the current one, snapped to the ends so
    the actual first/last numbers appear (rather than an ellipsis) when the window is already
    against that edge. The "First"/"Last" jump links, each paired with an ellipsis, appear
    only when the window does not already reach that edge, and an edge that is only one step
    away is absorbed into the window so we never render an ellipsis that hides nothing.
    """
    if total <= 1:
        return None

    if number <= 3:
        lo, hi = 1, min(3, total)
    elif number >= total - 2:
        lo, hi = max(1, total - 2), total
    else:
        lo, hi = number - 1, number + 1

    # Absorb an edge that's only one step beyond the window (hiding a single number behind
    # "First …"/"… Last" would be pointless), e.g. number 3 of 10 shows 1 2 3, not 2 3 4.
    if lo == 2:
        lo = 1
    if hi == total - 1:
        hi = total

    return {
        "prev": number - 1 if number > 1 else None,
        "next": number + 1 if number < total else None,
        "show_first": lo > 1,
        "numbers": list(range(lo, hi + 1)),
        "show_last": hi < total,
        "current": number,
        "total": total,
    }


class ProblemCreateView(LoginRequiredMixin, _ProblemFormsetsMixin, CreateView):
    """Add a problem (with its content blocks and source files) to an assignment the user
    instructs."""

    model = Problem
    form_class = ProblemForm
    template_name = "homework/problem_form.html"

    def dispatch(self, request, *args, **kwargs) -> HttpResponseBase:
        self.assignment = get_object_or_404(
            Assignment,
            course__slug=kwargs["course_slug"],
            slug=kwargs["assignment_slug"],
            course__in=editable_courses(request.user),
        )
        return super().dispatch(request, *args, **kwargs)

    def _assignment(self) -> Assignment:
        return self.assignment

    def get_context_data(self, **kwargs) -> dict:
        context = super().get_context_data(**kwargs)
        context["assignment"] = self.assignment
        return context

    def form_valid(self, form) -> HttpResponse:
        form.instance.assignment = self.assignment
        return super().form_valid(form)

    def get_success_url(self) -> str:
        return self.object.get_absolute_url()


class ProblemUpdateView(
    LoginRequiredMixin, _ProblemFormsetsMixin, ResolvedObjectMixin, UpdateView
):
    """Edit a problem (and its content blocks and source files) in an assignment the user
    instructs."""

    model = Problem
    form_class = ProblemForm
    template_name = "homework/problem_form.html"
    object_resolver = staticmethod(_problem_by_number)

    def get_queryset(self) -> QuerySet:
        return editable_problems(self.request.user)

    def _assignment(self) -> Assignment:
        return self.object.assignment

    def get_context_data(self, **kwargs) -> dict:
        context = super().get_context_data(**kwargs)
        context["assignment"] = self.object.assignment
        context["visibility_warnings"] = hidden_here_visible_elsewhere(self.object)
        return context

    def get_success_url(self) -> str:
        return self.object.get_absolute_url()


class ProblemDetailView(LoginRequiredMixin, ResolvedObjectMixin, DetailView):
    """A problem's content blocks, editor, source files, and the viewer's own submission
    history for it."""

    model = Problem
    template_name = "homework/problem_detail.html"
    context_object_name = "problem"
    object_resolver = staticmethod(_problem_by_number)

    def get_queryset(self) -> QuerySet:
        return accessible_problems(self.request.user).select_related(
            "assignment", "assignment__course"
        )

    def get_context_data(self, **kwargs) -> dict:
        context = super().get_context_data(**kwargs)
        context["number"] = self.kwargs["number"]
        context["can_edit"] = self.object.assignment.course.is_instructor(
            self.request.user
        )
        context["pager"] = build_problem_pager(
            self.kwargs["number"], self.object.assignment.problems.count()
        )
        context["submissions"] = self.object.submissions.filter(
            user=self.request.user
        ).select_related("problem__assignment")
        due = self.object.assignment.due_date
        context["due_date"] = due
        context["past_due"] = bool(due and due < timezone.now())
        links = self.object.source_file_links.select_related("file")
        if self.object.assignment.course.is_course_staff(self.request.user):
            # Course staff (incl. TAs) see every attached file, tagged with whether
            # students can view it here.
            files = []
            for link in links:
                link.file.show_visibility = True
                link.file.visible_here = link.visible
                files.append(link.file)
            context["source_files"] = files
        else:
            context["source_files"] = [link.file for link in links if link.visible]
        # Leading text blocks (the statement) render above the source files, the rest below.
        blocks = list(self.object.blocks.all())
        intro_count = 0
        while (
            intro_count < len(blocks)
            and blocks[intro_count].block_type == ProblemBlock.BlockType.TEXT
        ):
            intro_count += 1
        context["intro_blocks"] = blocks[:intro_count]
        context["body_blocks"] = blocks[intro_count:]
        context["editable_blocks"] = self.object.blocks.filter(
            block_type=ProblemBlock.BlockType.EDITABLE_CODE
        ).order_by("order")
        # Load CodeMirror (base.html) for the editor + highlighted source-file viewers.
        context["use_codemirror"] = True
        return context


@method_decorator([login_required, require_POST], name="dispatch")
class ProblemRunView(View):
    """Run a problem's Lean code without recording a submission ("Run" button)."""

    def post(self, request, pk: int) -> HttpResponse:
        problem = get_object_or_404(accessible_problems(request.user), pk=pk)
        submission_code, _student_code, error = assemble_lean_submission_source(
            problem, request.POST
        )
        if error is not None:
            return HttpResponseBadRequest(error)

        result = run_lean_process(submission_code)
        if result.get("missing"):
            response = {
                "error": "Lean executable not found. Install Lean on the server or configure a Lean runtime.",
                "goals": [],
                "messages": [],
                "errors": ["Lean executable not found."],
            }
        elif result.get("sandbox_error"):
            response = build_lean_run_response(
                {
                    "error": "The server's Lean sandbox failed to start, so Lean could not "
                    "run. This is a server problem. Please tell your instructor.",
                    "stdout": result["stdout"],
                    "stderr": result["stderr"],
                },
                keep_internal=request.user.is_staff,
            )
        elif result.get("timeout"):
            response = build_lean_run_response(
                {
                    "error": "Lean execution timed out.",
                    "stdout": result["stdout"],
                    "stderr": result["stderr"],
                },
                keep_internal=request.user.is_staff,
            )
        else:
            response = build_lean_run_response(
                {
                    "returncode": result["returncode"],
                    "stdout": result["stdout"],
                    "stderr": result["stderr"],
                },
                keep_internal=request.user.is_staff,
            )
        return JsonResponse(response)


@method_decorator([login_required, require_POST], name="dispatch")
class ProblemSubmitView(View):
    """Grade a problem's Lean code and record the graded submission ("Submit" button)."""

    def post(self, request, pk: int) -> HttpResponse:
        problem = get_object_or_404(accessible_problems(request.user), pk=pk)
        submission_code, student_code, error = assemble_lean_submission_source(
            problem, request.POST
        )
        if error is not None:
            return HttpResponseBadRequest(error)

        submission = Submission.objects.create(
            problem=problem,
            user=request.user,
            code=submission_code,
            status=Submission.Status.PENDING,
        )

        status, result = grade_lean_submission(
            problem,
            submission_code,
            student_code,
            keep_internal=request.user.is_staff,
            user=request.user,
        )
        submission.status = status
        submission.result = result
        submission.save(update_fields=["status", "result"])

        score = problem.points if status == Submission.Status.PASSED else 0
        return JsonResponse(
            {
                "submission_id": submission.pk,
                "status": status,
                "result": result,
                "score": score,
                "possible_points": problem.points,
            }
        )


@method_decorator([login_required, require_POST], name="dispatch")
class ProblemReorderView(View):
    """Persist a drag-and-drop reordering of an assignment's problems (staff only).

    Accepts JSON ``{"order": [problem_pk, ...]}`` listing every problem in the assignment
    in its new order, and writes each problem's 0-based index back to ``Problem.order``
    (which drives ``Problem.position`` and the nested URLs). Scoping the assignment to the
    requester's taught courses keeps non-instructors out.
    """

    def post(self, request, course_slug: str, assignment_slug: str) -> HttpResponse:
        assignment = get_object_or_404(
            Assignment,
            course__slug=course_slug,
            slug=assignment_slug,
            course__in=editable_courses(request.user),
        )
        try:
            payload = json.loads(request.body)
            ordered_ids = [int(pk) for pk in payload["order"]]
        except (ValueError, TypeError, KeyError, json.JSONDecodeError):
            return HttpResponseBadRequest("Invalid reorder payload.")

        problems = list(assignment.problems.all())
        if sorted(ordered_ids) != sorted(problem.pk for problem in problems):
            return HttpResponseBadRequest(
                "Reorder must list every problem in the assignment exactly once."
            )

        index_by_pk = {pk: index for index, pk in enumerate(ordered_ids)}
        for problem in problems:
            problem.order = index_by_pk[problem.pk]
        Problem.objects.bulk_update(problems, ["order"])
        return JsonResponse({"ok": True})
