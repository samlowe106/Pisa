from typing import TYPE_CHECKING, ClassVar

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin

# View.as_view() reads cls.dispatch.__annotations__ at class-definition time (to copy them
# onto the view callable), which forces PEP 649's deferred evaluation to resolve dispatch()'s
# return annotation immediately: HttpResponseBase must be a real import here, not
# TYPE_CHECKING-only, or that resolution raises NameError at import time.
from django.http import HttpResponseBase  # noqa: TC002
from django.shortcuts import get_object_or_404, redirect
from django.template.defaultfilters import pluralize
from django.views.generic import (
    CreateView,
    DetailView,
    ListView,
    UpdateView,
    View,
)

from ..forms import AssignmentForm, AttachSourceFileForm
from ..models import Assignment, LeanSourceFile, ProblemSourceFile, Role
from ..selectors import (
    accessible_assignments,
    editable_assignments,
    editable_courses,
    is_student_anywhere,
)
from .mixins import FormsetMixin, ResolvedObjectMixin
from .problems import ProblemFormSet

if TYPE_CHECKING:
    from django.db.models import QuerySet
    from django.http import HttpResponse


# Not return-typed: request.user is `User | AnonymousUser` to django-stubs (see
# LeanSourceFileListView.get_queryset), which the created_by lookup won't accept.
def _own_source_files(user):
    return LeanSourceFile.objects.filter(created_by=user)


def _assignment_by_slug(assignment_queryset, kwargs) -> Assignment:
    """Resolve an assignment from nested URL kwargs (course_slug, assignment_slug)."""
    return get_object_or_404(
        assignment_queryset,
        course__slug=kwargs["course_slug"],
        slug=kwargs["assignment_slug"],
    )


class AssignmentListView(LoginRequiredMixin, ListView):
    """A student's published assignments across the courses they're enrolled in. Assignments
    are course-specific, so this page is only for students; staff manage assignments from
    each course's page."""

    model = Assignment
    template_name = "homework/assignment_list.html"
    context_object_name = "assignments"

    def dispatch(self, request, *args, **kwargs) -> HttpResponseBase:
        if request.user.is_authenticated and not is_student_anywhere(request.user):
            return redirect("homework:course_list")
        return super().dispatch(request, *args, **kwargs)

    def get_queryset(self):
        return (
            Assignment.objects.filter(
                is_published=True,
                course__enrollments__user=self.request.user,
                course__enrollments__role=Role.STUDENT,
            )
            .select_related("course")
            .order_by("-created_at")
        )


class AssignmentDetailView(LoginRequiredMixin, ResolvedObjectMixin, DetailView):
    """An assignment's problems, plus its imported Lean source files: every file for course
    staff, only the files visible on at least one problem for students."""

    model = Assignment
    template_name = "homework/assignment_detail.html"
    context_object_name = "assignment"
    object_resolver = staticmethod(_assignment_by_slug)

    def get_queryset(self) -> QuerySet:
        return accessible_assignments(self.request.user)

    def get_context_data(self, **kwargs) -> dict:
        context = super().get_context_data(**kwargs)
        course = self.object.course
        user = self.request.user
        context["can_edit"] = course.is_instructor(user)
        # Course staff (incl. TAs) see every attached file; students see files visible on
        # at least one of the assignment's problems. One filter() call, so both conditions
        # apply to the same link row.
        link_filter = {"problem_links__problem__assignment": self.object}
        if not course.is_course_staff(user):
            link_filter["problem_links__visible"] = True
        context["source_files"] = (
            LeanSourceFile.objects.filter(**link_filter).distinct().order_by("pk")
        )
        if context["can_edit"]:
            context["attach_form"] = AttachSourceFileForm(
                file_queryset=_own_source_files(user)
            )
        # Load CodeMirror so imported source files are syntax-highlighted (base.html).
        context["use_codemirror"] = True
        return context


class AssignmentCreateView(LoginRequiredMixin, FormsetMixin, CreateView):
    """Create an assignment (with its problem formset) in a course the user instructs."""

    model = Assignment
    form_class = AssignmentForm
    template_name = "homework/assignment_form.html"
    formset_classes: ClassVar = {"problem_formset": ProblemFormSet}

    # Not return-typed: form.fields["course"] is the base Field type per django-stubs, so
    # setting .queryset needs a cast, more ceremony than the annotation is worth.
    def get_form(self, form_class=None):
        form = super().get_form(form_class)
        form.fields["course"].queryset = editable_courses(self.request.user)
        return form

    def get_initial(self) -> dict:
        initial = super().get_initial()
        course_slug = self.kwargs.get("course_slug") or self.request.GET.get("course")
        if course_slug:
            initial["course"] = get_object_or_404(
                editable_courses(self.request.user), slug=course_slug
            )
        return initial

    def form_valid(self, form) -> HttpResponse:
        form.instance.created_by = self.request.user
        return super().form_valid(form)

    def get_success_url(self) -> str:
        return self.object.get_absolute_url()


class AssignmentUpdateView(
    LoginRequiredMixin, FormsetMixin, ResolvedObjectMixin, UpdateView
):
    """Edit an assignment (and its problem formset) in a course the user instructs."""

    model = Assignment
    form_class = AssignmentForm
    template_name = "homework/assignment_form.html"
    formset_classes: ClassVar = {"problem_formset": ProblemFormSet}
    object_resolver = staticmethod(_assignment_by_slug)

    def get_queryset(self) -> QuerySet:
        return editable_assignments(self.request.user)

    # Not return-typed: same reason as AssignmentCreateView.get_form above.
    def get_form(self, form_class=None):
        form = super().get_form(form_class)
        form.fields["course"].queryset = editable_courses(self.request.user)
        return form

    def get_success_url(self) -> str:
        return self.object.get_absolute_url()


class AssignmentAttachSourceFileView(LoginRequiredMixin, View):
    """Attach one of the editor's library files to every problem in an assignment. Problems
    that already have the file keep their current visibility."""

    def post(self, request, course_slug: str, assignment_slug: str) -> HttpResponse:
        assignment = _assignment_by_slug(
            editable_assignments(request.user),
            {"course_slug": course_slug, "assignment_slug": assignment_slug},
        )
        form = AttachSourceFileForm(
            request.POST,
            file_queryset=_own_source_files(request.user),
        )
        if not form.is_valid():
            messages.error(request, "Choose one of your source files to attach.")
            return redirect(assignment.get_absolute_url())
        source_file = form.cleaned_data["file"]
        existing = set(
            ProblemSourceFile.objects.filter(
                problem__assignment=assignment, file=source_file
            ).values_list("problem_id", flat=True)
        )
        new_links = [
            ProblemSourceFile(
                problem=problem,
                file=source_file,
                visible=form.cleaned_data["visible"],
            )
            for problem in assignment.problems.all()
            if problem.pk not in existing
        ]
        ProblemSourceFile.objects.bulk_create(new_links)
        messages.success(
            request,
            f"Attached “{source_file.title}” to {len(new_links)} "
            f"problem{pluralize(len(new_links))}.",
        )
        return redirect(assignment.get_absolute_url())
