"""Coverage for apps/homework/views/problems.py and lean_runner.py: the pure helpers (pager,
Lean-output parsing, executable resolution) and the run/submit/detail request handlers.
"""

from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from apps.homework.lean_runner import get_lean_executable, parse_lean_feedback
from apps.homework.models import (
    LeanSourceFile,
    Problem,
    ProblemBlock,
    ProblemSourceFile,
    Submission,
)
from apps.homework.views.problems import build_problem_pager

from .utils import make_role_matrix, requires_lean


class PagerTests(SimpleTestCase):
    def test_single_problem_has_no_pager(self):
        self.assertIsNone(build_problem_pager(1, 1))

    def test_window_near_the_start_snaps_and_absorbs_edges(self):
        pager = build_problem_pager(1, 4)
        self.assertIsNone(pager["prev"])
        self.assertEqual(pager["next"], 2)
        self.assertFalse(pager["show_first"])
        self.assertEqual(pager["numbers"], [1, 2, 3, 4])  # hi==total-1 absorbed

    def test_window_near_the_end(self):
        pager = build_problem_pager(4, 4)
        self.assertEqual(pager["numbers"], [1, 2, 3, 4])  # lo==2 absorbed to 1
        self.assertIsNone(pager["next"])

    def test_window_in_the_middle_shows_both_jumps(self):
        pager = build_problem_pager(5, 10)
        self.assertEqual(pager["numbers"], [4, 5, 6])
        self.assertTrue(pager["show_first"])
        self.assertTrue(pager["show_last"])

    def test_long_list_at_the_high_end(self):
        pager = build_problem_pager(9, 10)
        self.assertEqual(pager["numbers"], [8, 9, 10])
        self.assertTrue(pager["show_first"])
        self.assertFalse(pager["show_last"])


class ParseLeanFeedbackTests(SimpleTestCase):
    def test_classifies_each_line_kind(self):
        parsed = parse_lean_feedback(
            stdout="goal: ⊢ True\nmsg: hello\nplain note",
            stderr="error: boom\nwarning: careful\n⊢ leftover",
        )
        self.assertIn("⊢ True", parsed["goals"])
        self.assertIn("⊢ leftover", parsed["goals"])
        self.assertIn("hello", parsed["messages"])
        self.assertTrue(any("error: boom" in e for e in parsed["errors"]))
        self.assertTrue(any("careful" in m for m in parsed["messages"]))

    def test_clean_success_gets_a_friendly_message(self):
        parsed = parse_lean_feedback(stdout="", stderr="", returncode=0)
        self.assertEqual(parsed["messages"], ["Lean ran with no errors :)"])

    def test_success_with_bare_stdout_keeps_it(self):
        parsed = parse_lean_feedback(stdout="   ", stderr="", returncode=0)
        self.assertEqual(parsed["messages"], ["Lean ran with no errors :)"])


class GetLeanExecutableTests(SimpleTestCase):
    @override_settings(LEAN_EXECUTABLE="/usr/bin/true")
    def test_explicit_setting_wins(self):
        self.assertEqual(get_lean_executable(), "/usr/bin/true")


class ProblemDetailViewTests(TestCase):
    def setUp(self):
        self.m = make_role_matrix()
        # A second problem so the detail page renders a pager.
        Problem.objects.create(
            assignment=self.m["assignment"], title="P2", points=1, order=1
        )
        # A source file shown on problem 1, so the detail page exercises both the staff
        # (tagged-visibility) and student (visible-only) file lists.
        source = LeanSourceFile.objects.create(
            title="Prelude", slug="prelude", created_by=self.m["instructor"]
        )
        ProblemSourceFile.objects.create(problem=self.m["problem"], file=source)

    def test_staff_detail_renders_with_pager_and_source_files(self):
        self.client.force_login(self.m["instructor"])
        response = self.client.get("/courses/test-course/hw1/1/")
        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(response.context["pager"])  # 2 problems -> pager shown
        self.assertTrue(response.context["can_edit"])

    def test_student_detail_renders(self):
        self.client.force_login(self.m["student"])
        response = self.client.get("/courses/test-course/hw1/2/")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context["can_edit"])

    def test_leading_text_blocks_render_above_source_files(self):
        problem = self.m["problem"]
        problem.blocks.update(order=2)
        statement = ProblemBlock.objects.create(
            problem=problem, block_type=ProblemBlock.BlockType.TEXT, order=0
        )
        hint = ProblemBlock.objects.create(
            problem=problem, block_type=ProblemBlock.BlockType.TEXT, order=3
        )
        self.client.force_login(self.m["student"])
        context = self.client.get("/courses/test-course/hw1/1/").context
        self.assertEqual(context["intro_blocks"], [statement])
        self.assertEqual(context["body_blocks"][-1], hint)


class ProblemRunSubmitTests(TestCase):
    def setUp(self):
        self.m = make_role_matrix()
        self.run_url = reverse(
            "homework:problem_run", kwargs={"pk": self.m["problem"].pk}
        )
        self.submit_url = reverse(
            "homework:problem_submit", kwargs={"pk": self.m["problem"].pk}
        )

    def test_run_without_code_is_a_bad_request(self):
        self.client.force_login(self.m["student"])
        self.assertEqual(self.client.post(self.run_url, {}).status_code, 400)

    def test_submit_without_code_is_a_bad_request(self):
        self.client.force_login(self.m["student"])
        self.assertEqual(self.client.post(self.submit_url, {}).status_code, 400)

    @requires_lean
    @override_settings(LEAN_SANDBOX_WRAPPER=[])  # Layer 1 only: don't depend on bwrap
    def test_run_returns_feedback_json(self):
        self.client.force_login(self.m["student"])
        response = self.client.post(
            self.run_url, {"code": "theorem t : True := trivial"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("messages", response.json())

    @requires_lean
    @override_settings(LEAN_SANDBOX_WRAPPER=[])
    def test_submit_records_a_passing_submission(self):
        self.client.force_login(self.m["student"])
        response = self.client.post(
            self.submit_url, {"code": "theorem t : True := trivial"}
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["status"], Submission.Status.PASSED)
        self.assertEqual(payload["score"], self.m["problem"].points)
        self.assertTrue(
            Submission.objects.filter(
                problem=self.m["problem"], user=self.m["student"]
            ).exists()
        )


class ProblemCreateUpdateViewTests(TestCase):
    def setUp(self):
        self.m = make_role_matrix()

    def test_create_page_renders_for_instructor(self):
        self.client.force_login(self.m["instructor"])
        url = reverse(
            "homework:problem_create",
            kwargs={"course_slug": "test-course", "assignment_slug": "hw1"},
        )
        self.assertEqual(self.client.get(url).status_code, 200)

    def test_update_page_renders_for_instructor(self):
        self.client.force_login(self.m["instructor"])
        url = reverse(
            "homework:problem_update",
            kwargs={
                "course_slug": "test-course",
                "assignment_slug": "hw1",
                "number": 1,
            },
        )
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["assignment"], self.m["assignment"])


class ProblemSourceFileTests(TestCase):
    """Per-problem file attachments: the problem form's file formset, the cross-problem
    visibility warning, and the assignment page's attach-to-all action."""

    def setUp(self):
        self.m = make_role_matrix()
        self.p2 = Problem.objects.create(
            assignment=self.m["assignment"], title="P2", points=1, order=1
        )
        self.lib = LeanSourceFile.objects.create(
            title="Lib", slug="lib", created_by=self.m["instructor"]
        )
        self.update_url = reverse(
            "homework:problem_update",
            kwargs={
                "course_slug": "test-course",
                "assignment_slug": "hw1",
                "number": 1,
            },
        )
        self.attach_url = reverse(
            "homework:assignment_attach_source_file",
            kwargs={"course_slug": "test-course", "assignment_slug": "hw1"},
        )

    def _post_problem(self, *file_rows):
        data = {
            "points": 1,
            "order": 0,
            "blocks-TOTAL_FORMS": "0",
            "blocks-INITIAL_FORMS": "0",
            "source_file_links-TOTAL_FORMS": str(len(file_rows)),
            "source_file_links-INITIAL_FORMS": "0",
        }
        for i, (source_file, visible) in enumerate(file_rows):
            data[f"source_file_links-{i}-file"] = source_file.pk
            if visible:
                data[f"source_file_links-{i}-visible"] = "on"
        return self.client.post(self.update_url, data)

    def test_problem_form_attaches_a_hidden_file(self):
        self.client.force_login(self.m["instructor"])
        response = self._post_problem((self.lib, False))
        self.assertEqual(response.status_code, 302)
        link = self.m["problem"].source_file_links.get()
        self.assertEqual((link.file, link.visible), (self.lib, False))

    def test_problem_form_rejects_the_same_file_twice(self):
        self.client.force_login(self.m["instructor"])
        response = self._post_problem((self.lib, True), (self.lib, False))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(self.m["problem"].source_file_links.exists())

    def test_problem_form_offers_only_attachable_files(self):
        LeanSourceFile.objects.create(title="Other", slug="other")
        self.client.force_login(self.m["instructor"])
        response = self.client.get(self.update_url)
        file_field = response.context["source_file_formset"].forms[0].fields["file"]
        self.assertEqual(list(file_field.queryset), [self.lib])

    def test_warns_when_hidden_here_but_visible_on_another_problem(self):
        ProblemSourceFile.objects.create(
            problem=self.m["problem"], file=self.lib, visible=False
        )
        ProblemSourceFile.objects.create(problem=self.p2, file=self.lib, visible=True)
        self.client.force_login(self.m["instructor"])
        warnings = self.client.get(self.update_url).context["visibility_warnings"]
        self.assertEqual(warnings, [{"file": self.lib, "problem": "P2"}])

    def test_attach_to_all_problems_keeps_existing_visibility(self):
        ProblemSourceFile.objects.create(problem=self.p2, file=self.lib, visible=True)
        self.client.force_login(self.m["instructor"])
        response = self.client.post(self.attach_url, {"file": self.lib.pk})
        self.assertEqual(response.status_code, 302)
        visibility = dict(
            ProblemSourceFile.objects.filter(file=self.lib).values_list(
                "problem_id", "visible"
            )
        )
        self.assertEqual(visibility, {self.m["problem"].pk: False, self.p2.pk: True})

    def test_attach_to_all_requires_edit_access(self):
        self.client.force_login(self.m["ta"])
        response = self.client.post(self.attach_url, {"file": self.lib.pk})
        self.assertEqual(response.status_code, 404)
        self.assertFalse(ProblemSourceFile.objects.exists())

    def test_students_see_only_visible_files_on_the_assignment_page(self):
        hidden = LeanSourceFile.objects.create(title="Hidden", slug="hidden")
        ProblemSourceFile.objects.create(problem=self.m["problem"], file=self.lib)
        ProblemSourceFile.objects.create(problem=self.p2, file=hidden, visible=False)
        url = "/courses/test-course/hw1/"
        self.client.force_login(self.m["student"])
        self.assertEqual(list(self.client.get(url).context["source_files"]), [self.lib])
        self.client.force_login(self.m["ta"])
        self.assertEqual(
            list(self.client.get(url).context["source_files"]), [self.lib, hidden]
        )
