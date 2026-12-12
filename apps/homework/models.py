from typing import TYPE_CHECKING

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import models
from django.templatetags.static import static
from django.urls import reverse

from .thumbnails import THUMBNAIL_PRESET_DIR, _thumbnail_preset_attribution

if TYPE_CHECKING:
    from django.db.models import QuerySet

User = get_user_model()

# Slugs that would shadow literal segments in the nested course/assignment/problem URLs.
RESERVED_COURSE_SLUGS = {"create"}
RESERVED_ASSIGNMENT_SLUGS = {
    "edit",
    "enroll",
    "export",
    "assignments",
    "problems",
    "new",
    "create",
}


def validate_course_slug(value: str) -> None:
    if value in RESERVED_COURSE_SLUGS:
        raise ValidationError(f"'{value}' is a reserved slug; please choose another.")


def validate_assignment_slug(value: str) -> None:
    if value in RESERVED_ASSIGNMENT_SLUGS:
        raise ValidationError(f"'{value}' is a reserved slug; please choose another.")


# Module-level rather than nested so each model's Meta.constraints can reference them.
class CourseScoring(models.TextChoices):
    BEST = "best", "Best attempt"
    RECENT = "recent", "Most recent submission"
    SUPERSCORE = "superscore", "Superscored"


class BlockType(models.TextChoices):
    TEXT = "text", "Plain Text"
    FIXED_CODE = "fixed_code", "Fixed Code"
    EDITABLE_CODE = "editable_code", "Editable Code"


class SubmissionStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    PASSED = "passed", "Passed"
    FAILED = "failed", "Failed"
    ERROR = "error", "Error"


class Role(models.TextChoices):
    INSTRUCTOR = "instructor", "Instructor"
    TA = "ta", "Teaching assistant"
    STUDENT = "student", "Student"


STAFF_ROLES = (Role.INSTRUCTOR, Role.TA)


class Course(models.Model):
    Scoring = CourseScoring

    title = models.CharField(max_length=255)
    slug = models.SlugField(
        max_length=100, unique=True, validators=[validate_course_slug]
    )
    description = models.TextField(blank=True)
    scoring_method = models.CharField(
        max_length=20,
        choices=CourseScoring,
        default=CourseScoring.BEST,
        help_text="How each student's score on a problem is derived from their submissions.",
    )
    # Thumbnail: an uploaded image, or the filename of a site-provided preset (see below).
    thumbnail = models.ImageField(upload_to="course_thumbnails/", blank=True)
    thumbnail_preset = models.CharField(max_length=120, blank=True)
    is_active = models.BooleanField(
        default=True,
        help_text="Inactive courses are filed under “Previous courses” for students.",
    )
    # Per-course letter-grade cutoffs (minimum %); F is anything below the D cutoff.
    grade_a_min = models.PositiveSmallIntegerField(default=90)
    grade_b_min = models.PositiveSmallIntegerField(default=80)
    grade_c_min = models.PositiveSmallIntegerField(default=70)
    grade_d_min = models.PositiveSmallIntegerField(default=60)
    # Offering identity: which run of the course this is, and the offering it was renewed from
    # (its previous term/section): see ops.renew_course().
    term = models.CharField(max_length=60, blank=True, help_text="e.g. “Summer 2026”.")
    section = models.CharField(
        max_length=60, blank=True, help_text="e.g. “Section 002”."
    )
    renewed_from: models.ForeignKey = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="renewals",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(scoring_method__in=CourseScoring.values),
                name="course_scoring_method_valid",
            ),
            # Mirrors CourseForm.clean(); PositiveSmallIntegerField already covers >= 0.
            models.CheckConstraint(
                condition=models.Q(grade_a_min__lte=100)
                & models.Q(grade_a_min__gt=models.F("grade_b_min"))
                & models.Q(grade_b_min__gt=models.F("grade_c_min"))
                & models.Q(grade_c_min__gt=models.F("grade_d_min")),
                name="course_grade_cutoffs_descend",
            ),
        ]

    def __str__(self) -> str:
        return self.title

    def get_absolute_url(self) -> str:
        return reverse("homework:course_detail", kwargs={"slug": self.slug})

    @property
    def display_name(self) -> str:
        """Title qualified by term/section, e.g. “Intro to Lean (Summer 2026 · Section 2)”."""
        qualifier = " · ".join(part for part in (self.term, self.section) if part)
        return f"{self.title} ({qualifier})" if qualifier else self.title

    @property
    def thumbnail_url(self) -> str:
        """The course thumbnail URL: an uploaded image wins, else a chosen preset, else ''."""
        if self.thumbnail:
            return self.thumbnail.url
        if self.thumbnail_preset:
            return static(f"{THUMBNAIL_PRESET_DIR}/{self.thumbnail_preset}")
        return ""

    @property
    def thumbnail_credit(self) -> dict | None:
        """Attribution dict for the chosen preset thumbnail; None for uploads or no preset."""
        if self.thumbnail or not self.thumbnail_preset:
            return None
        return _thumbnail_preset_attribution(self.thumbnail_preset) or None

    def grade_bands(self) -> list[tuple[int, str, str]]:
        """(minimum %, letter, css class) bands, highest first; F is below the D cutoff."""
        return [
            (self.grade_a_min, "A", "grade-a"),
            (self.grade_b_min, "B", "grade-b"),
            (self.grade_c_min, "C", "grade-c"),
            (self.grade_d_min, "D", "grade-d"),
        ]

    def letter_for(self, percent: float) -> tuple[str, str]:
        """The (letter, css class) for a percentage under this course's grade bands."""
        for threshold, letter, css_class in self.grade_bands():
            if percent >= threshold:
                return letter, css_class
        return "F", "grade-f"

    # region Per-course roles
    # Site admins (user.is_staff) outrank everyone in every course;
    # capability is hierarchical: admin ⊇ instructor ⊇ TA ⊇ student.

    def is_instructor(self, user) -> bool:
        """Edit access: a site admin or one of this course's instructors. Instructors can
        edit content, export grades, and manage TAs/students."""
        return bool(user.is_staff) or self.role_of(user) == Role.INSTRUCTOR

    def is_course_staff(self, user) -> bool:
        """Staff-side *view* access (grades, drafts, all source files): admin, instructor,
        or TA. TAs get this but cannot edit or export."""
        return bool(user.is_staff) or self.role_of(user) in STAFF_ROLES

    def can_manage_instructors(self, user) -> bool:
        """Only site admins add or remove instructors."""
        return bool(user.is_staff)

    def role_of(self, user) -> str | None:
        """The user's role label ("admin" for site admins), or None if not enrolled."""
        if user.is_staff:
            return "admin"
        return (
            self.enrollments.filter(user_id=user.pk)
            .values_list("role", flat=True)
            .first()
        )

    # endregion

    # region Roster

    def users_with_role(self, role: str) -> QuerySet:
        return User.objects.filter(enrollments__course=self, enrollments__role=role)

    @property
    def instructors(self) -> QuerySet:
        return self.users_with_role(Role.INSTRUCTOR)

    @property
    def tas(self) -> QuerySet:
        return self.users_with_role(Role.TA)

    @property
    def students(self) -> QuerySet:
        return self.users_with_role(Role.STUDENT)

    def enroll(self, user, role: str) -> None:
        """Give ``user`` ``role`` in this course, replacing any role they already hold."""
        Enrollment.objects.update_or_create(
            course=self, user=user, defaults={"role": role}
        )

    def set_role_members(self, role: str, users) -> None:
        """Make ``users`` exactly the members holding ``role``. Users moved in from another
        role change role; members not listed lose this role (and their enrollment)."""
        users = list(users)
        self.enrollments.filter(role=role).exclude(
            user_id__in=[u.pk for u in users]
        ).delete()
        for user in users:
            self.enroll(user, role)

    def unenroll(self, user) -> None:
        self.enrollments.filter(user_id=user.pk).delete()

    # endregion


class Enrollment(models.Model):
    """A user's single role in a course."""

    course = models.ForeignKey(
        Course, on_delete=models.CASCADE, related_name="enrollments"
    )
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="enrollments")
    role = models.CharField(max_length=20, choices=Role)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["course", "user"], name="enrollment_one_role_per_course"
            ),
            models.CheckConstraint(
                condition=models.Q(role__in=Role.values), name="enrollment_role_valid"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.user} ({self.get_role_display()}) in {self.course}"


class Assignment(models.Model):
    course = models.ForeignKey(
        Course,
        on_delete=models.CASCADE,
        related_name="assignments",
    )
    title = models.CharField(max_length=255)
    # Unique per course (not globally), so different courses can reuse a slug like "hw1".
    slug = models.SlugField(max_length=100, validators=[validate_assignment_slug])
    description = models.TextField(blank=True)
    created_by: models.ForeignKey = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True
    )
    created_at = models.DateTimeField(auto_now_add=True)
    due_date: models.DateTimeField = models.DateTimeField(null=True, blank=True)
    is_published = models.BooleanField(default=False)

    class Meta:
        ordering = ["-created_at"]
        unique_together = ["course", "slug"]

    def __str__(self) -> str:
        return f"{self.course.title}: {self.title}"

    def get_absolute_url(self) -> str:
        return reverse(
            "homework:assignment_detail",
            kwargs={"course_slug": self.course.slug, "assignment_slug": self.slug},
        )


class LeanSourceFile(models.Model):
    title = models.CharField(max_length=255)
    slug = models.SlugField(max_length=100, unique=True)
    content = models.TextField(blank=True)
    # SET_NULL so deleting an author doesn't pull the file out of other courses' problems.
    created_by: models.ForeignKey = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="lean_source_files",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["title"]

    def __str__(self) -> str:
        return self.title


class Problem(models.Model):
    assignment = models.ForeignKey(
        Assignment, on_delete=models.CASCADE, related_name="problems"
    )
    # Every attached file is compiled into submissions; ProblemSourceFile.visible decides
    # whether students can read it on this problem.
    source_files: models.ManyToManyField = models.ManyToManyField(
        "LeanSourceFile",
        through="ProblemSourceFile",
        blank=True,
        related_name="problems",
    )
    title = models.CharField(
        max_length=255,
        blank=True,
        help_text="Optional display name shown to students; defaults to its position, e.g. Problem 3.",
    )
    required_code = models.TextField(
        blank=True,
        default="",
        help_text="A code snippet that must remain in student submissions.",
    )
    grading_stub = models.TextField(
        blank=True,
        default="",
        help_text="Optional Lean code appended to submissions for grading.",
    )
    order = models.PositiveIntegerField(default=0)
    points = models.PositiveIntegerField(
        default=1, help_text="Points awarded for solving this problem"
    )
    # region Submission policy (see apps/homework/lean_policy.py)
    allowed_constructs = models.JSONField(
        default=list,
        blank=True,
        help_text=(
            "Disallowed Lean constructs (sorry, axiom, IO, #eval, …) to re-permit for this "
            "problem. Empty = enforce the full blacklist."
        ),
    )
    axiom_target = models.CharField(
        max_length=200,
        blank=True,
        help_text=(
            "Declaration to audit with `#print axioms` after a successful compile (e.g. the "
            "theorem the student proves). Blank = skip the axiom check."
        ),
    )
    allowed_axioms = models.JSONField(
        default=list,
        blank=True,
        help_text=(
            "Extra axioms the proof may depend on, beyond Lean's standard "
            "sound ones (propext, Classical.choice, Quot.sound): e.g. axioms this problem "
            "provides."
        ),
    )
    # endregion
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["order", "created_at"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(points__gte=1), name="problem_points_positive"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.assignment.title}: {self.display_name}"

    def get_absolute_url(self) -> str:
        return reverse(
            "homework:problem_detail",
            kwargs={
                "course_slug": self.assignment.course.slug,
                "assignment_slug": self.assignment.slug,
                "number": self.position,
            },
        )

    @property
    def position(self) -> int:
        """1-based index of this problem within its assignment (the URL number).

        Iterates the related manager (rather than ``values_list``) so a caller that
        ``prefetch_related("problems")`` pays no query here; otherwise it's one query.
        """
        for index, problem in enumerate(self.assignment.problems.all(), start=1):
            if problem.pk == self.pk:
                return index
        return 1

    @property
    def display_name(self) -> str:
        """Human-facing name: the optional title, else a lazy "Problem N" by position.

        Resolved on access rather than stored, so it never goes stale when problems are
        reordered. In ordered template loops prefer ``forloop.counter`` to avoid the extra
        position query this does.
        """
        if self.title:
            return self.title
        if self.pk:
            return f"Problem {self.position}"
        return "Problem"


class ProblemSourceFile(models.Model):
    problem = models.ForeignKey(
        Problem, on_delete=models.CASCADE, related_name="source_file_links"
    )
    file = models.ForeignKey(
        LeanSourceFile, on_delete=models.CASCADE, related_name="problem_links"
    )
    visible = models.BooleanField(
        default=True,
        help_text="Students can read this file on the problem. Hidden files still compile.",
    )

    class Meta:
        # Files compile in this order, so it must be stable.
        ordering = ["file_id"]
        constraints = [
            models.UniqueConstraint(
                fields=["problem", "file"], name="problemsourcefile_unique"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.file} on {self.problem}"


class ProblemBlock(models.Model):
    BlockType = BlockType

    problem = models.ForeignKey(
        Problem, on_delete=models.CASCADE, related_name="blocks"
    )
    block_type = models.CharField(
        max_length=20, choices=BlockType, default=BlockType.EDITABLE_CODE
    )
    content = models.TextField(blank=True)
    order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["order"]
        unique_together = ["problem", "order"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(block_type__in=BlockType.values),
                name="problemblock_block_type_valid",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.problem.title} - {self.get_block_type_display()} (#{self.order})"


class Submission(models.Model):
    Status = SubmissionStatus

    problem = models.ForeignKey(
        Problem, on_delete=models.CASCADE, related_name="submissions"
    )
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="submissions")
    code = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)
    status = models.CharField(
        max_length=10, choices=SubmissionStatus, default=SubmissionStatus.PENDING
    )
    result = models.TextField(blank=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(status__in=SubmissionStatus.values),
                name="submission_status_valid",
            ),
        ]
        indexes = [
            # Grading and the attempt list fetch one user's submissions to one problem,
            # newest first.
            models.Index(
                fields=["problem", "user", "created_at"],
                name="submission_problem_user_idx",
            ),
        ]

    def __str__(self) -> str:
        return (
            f"Submission {self.pk} for {self.problem.display_name} "
            f"by {self.user.username}"
        )

    @property
    def is_late(self) -> bool:
        """Submitted after the assignment's due date (if one is set)."""
        due = self.problem.assignment.due_date
        return bool(due and self.created_at and self.created_at > due)
