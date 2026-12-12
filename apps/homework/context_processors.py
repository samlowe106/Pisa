from .models import STAFF_ROLES, Enrollment, Role


def roles(request) -> dict[str, bool]:
    """Per-request role flags for templates (nav, buttons).

    - ``is_site_admin``: Django staff flag; runs the whole site, creates courses.
    - ``is_instructor_anywhere``: admin, or an instructor of at least one course.
    - ``is_course_staff_anywhere``: the above, or a TA of at least one course.
    - ``is_student_anywhere``: enrolled as a student in at least one course (gates the
      student-only Assignments page).
    """
    user = request.user
    if not user.is_authenticated:
        return {}
    is_admin = bool(user.is_staff)
    roles_held = set(
        Enrollment.objects.filter(user=user).values_list("role", flat=True).distinct()
    )
    is_instructor_anywhere = is_admin or Role.INSTRUCTOR in roles_held
    is_course_staff_anywhere = is_admin or bool(roles_held & set(STAFF_ROLES))
    return {
        "is_site_admin": is_admin,
        "is_instructor_anywhere": is_instructor_anywhere,
        "is_course_staff_anywhere": is_course_staff_anywhere,
        "is_student_anywhere": Role.STUDENT in roles_held,
    }
