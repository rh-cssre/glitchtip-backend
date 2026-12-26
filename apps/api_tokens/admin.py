from django import forms
from django.contrib import admin

from .models import TOKEN_SCOPES, APIToken, mask_to_scopes, scopes_to_mask


class ScopesField(forms.MultipleChoiceField):
    widget = forms.CheckboxSelectMultiple

    def prepare_value(self, value):
        return mask_to_scopes(value) if isinstance(value, int) else value

    def has_changed(self, initial, data):
        return super().has_changed(self.prepare_value(initial), data)

    def clean(self, value):
        return scopes_to_mask(super().clean(value))


class APITokenForm(forms.ModelForm):
    scopes = ScopesField(choices=[(s, s) for s in TOKEN_SCOPES], required=False)


@admin.register(APIToken)
class APITokenAdmin(admin.ModelAdmin):
    form = APITokenForm
    raw_id_fields = ("user",)
    list_display = ("token", "user", "label")
    readonly_fields = ("token",)
