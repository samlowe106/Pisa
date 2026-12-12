"""Access-control query selectors: who may view or edit which courses/assignments/problems.

Every permission-scoped queryset the views use lives here, so the whole visibility surface is
auditable in one place. Admins (``user.is_staff``) see and edit everything; course staff
(instructors + TAs) see their courses' drafts; students see only published material.
"""

from typing import TYPE_CHECKING

from django.db.models import Q

from .models import STAFF_ROLES, Assignment, Course, Problem, Role

if TYPE_CHECKING:
    from django.db.models import QuerySet


def _staff_course_ids(user) -> list[int]:
    """Ids of courses where the user is instructor or TA (admins handled separately)."""
    return list(
        Course.objects.filter(
            enrollments__user=user, enrollments__role__in=STAFF_ROLES
        ).values_list("id", flat=True)
    )


# region View access


def is_student_anywhere(user) -> bool:
    """True if the user is enrolled as a student in at least one course."""
    return Course.objects.filter(
        enrollments__user=user, enrollments__role=Role.STUDENT
    ).exists()


def accessible_assignments(user) -> QuerySet:
    """Assignments a user may view: everything in courses where they're course staff (admins
    see every course), plus published assignments in courses where they're a student."""
    if user.is_staff:
        return Assignment.objects.all()
    return Assignment.objects.filter(
        Q(course_id__in=_staff_course_ids(user))
        | Q(
            is_published=True,
            course__enrollments__user=user,
            course__enrollments__role=Role.STUDENT,
        )
    ).distinct()


def accessible_problems(user) -> QuerySet:
    """Problems a user may view, mirroring ``accessible_assignments`` one level down."""
    if user.is_staff:
        return Problem.objects.all()
    return Problem.objects.filter(
        Q(assignment__course_id__in=_staff_course_ids(user))
        | Q(
            assignment__is_published=True,
            assignment__course__enrollments__user=user,
            assignment__course__enrollments__role=Role.STUDENT,
        )
    ).distinct()


# endregion

# region Edit access


def editable_courses(user) -> QuerySet:
    """Courses a user may edit/manage: all (admin) or those they instruct."""
    if user.is_staff:
        return Course.objects.all()
    return Course.objects.filter(
        enrollments__user=user, enrollments__role=Role.INSTRUCTOR
    )


def editable_assignments(user) -> QuerySet:
    """Assignments a user may edit/manage: all (admin) or those in courses they instruct."""
    if user.is_staff:
        return Assignment.objects.all()
    return Assignment.objects.filter(
        course__enrollments__user=user, course__enrollments__role=Role.INSTRUCTOR
    )


def editable_problems(user) -> QuerySet:
    """Problems a user may edit/manage: all (admin) or those in courses they instruct."""
    if user.is_staff:
        return Problem.objects.all()
    return Problem.objects.filter(
        assignment__course__enrollments__user=user,
        assignment__course__enrollments__role=Role.INSTRUCTOR,
    )


# endregion
