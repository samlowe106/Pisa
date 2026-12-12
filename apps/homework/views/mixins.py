from typing import TYPE_CHECKING, Any, ClassVar

from django.contrib.auth.mixins import UserPassesTestMixin

from ..models import Enrollment, Role

if TYPE_CHECKING:
    from collections.abc import Callable

    from django.forms.models import BaseInlineFormSet


class StaffRequiredMixin(UserPassesTestMixin):
    """Restrict a view to site admins (Django staff), e.g. creating courses."""

    # No return/request annotations here: django-stubs types HttpRequest.user as
    # User | AnonymousUser, but this mixin is only ever combined with LoginRequiredMixin
    # (which the type system can't see), so a precise annotation needs a shared
    # AuthenticatedHttpRequest convention, not a one-file fix.
    def test_func(self):
        return bool(self.request.user.is_staff)


class InstructorAnywhereMixin(UserPassesTestMixin):
    """Allow site admins and anyone who instructs at least one course; used for the shared
    Lean source-file library."""

    def test_func(self):
        user = self.request.user
        return (
            bool(user.is_staff)
            or Enrollment.objects.filter(user=user, role=Role.INSTRUCTOR).exists()
        )


class ResolvedObjectMixin:
    """``get_object()`` for views whose object is found via nested URL kwargs, not pk/slug.

    Set ``object_resolver = staticmethod(resolver)`` where ``resolver(queryset, url_kwargs)``
    returns the object (404ing itself as appropriate).
    """

    object_resolver: Callable | None = None

    # Not return-typed: like FormsetMixin below, this bare mixin's self.get_queryset()/
    # self.kwargs only resolve once combined with a real View subclass.
    def get_object(self, queryset=None):
        return self.object_resolver(
            queryset if queryset is not None else self.get_queryset(), self.kwargs
        )


class FormsetMixin:
    """Manage related inline formsets alongside the main form on a Create/Update view.

    ``formset_classes`` maps each formset's template context name to its class. Each is built
    bound to POST data or to the object instance (with extra constructor kwargs from
    ``get_formset_kwargs``), exposed in the template context, and saved against the
    just-saved object when the main form and every formset validate. Views that need to stamp
    fields on the new instance (e.g. ``form.instance.created_by``) set them in their own
    ``form_valid`` before calling ``super().form_valid(form)``.
    """

    formset_classes: ClassVar[dict[str, type[BaseInlineFormSet[Any, Any, Any]]]] = {}

    # Not return-typed: FormsetMixin is a bare mixin (no base class), always combined with a
    # real View subclass at actual usage sites. `self.request`/`self.form_invalid`/
    # `super().get_context_data(...)`/`super().form_valid(...)` only resolve at runtime via
    # that combination, which mypy can't see from this file alone.
    def get_formset_kwargs(self, name):  # noqa: ARG002 (hook for subclasses)
        return {}

    def get_formsets(self):
        # Cached so the formsets validated in form_valid are the ones form_invalid renders.
        if getattr(self, "_formsets", None) is None:
            instance = getattr(self, "object", None)
            data = self.request.POST if self.request.method == "POST" else None
            self._formsets = {
                name: formset_class(
                    data, instance=instance, **self.get_formset_kwargs(name)
                )
                for name, formset_class in self.formset_classes.items()
            }
        return self._formsets

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        for name, formset in self.get_formsets().items():
            context.setdefault(name, formset)
        return context

    def form_valid(self, form):
        formsets = self.get_formsets().values()
        if not all(formset.is_valid() for formset in formsets):
            return self.form_invalid(form)
        self.object = form.save()
        for formset in formsets:
            formset.instance = self.object
            formset.save()
        return super().form_valid(form)
