from django import forms
from django.conf import settings

KINDS = [
    ("help", "I have a question"),
    ("problem", "Something is not working"),
    ("barrier", "I cannot use something (an accessibility barrier)"),
    ("security", "I have a security concern"),
    ("idea", "I have an idea"),
    ("comment", "Something else"),
]


class FeedbackForm(forms.Form):
    page = forms.CharField(widget=forms.HiddenInput, required=False)
    kind = forms.ChoiceField(
        label="What is this?",
        choices=KINDS,
        widget=forms.RadioSelect,
        initial="help",
        required=False,
        help_text="An accessibility barrier or a security concern is treated as urgent. A security concern is read only by the CPUC's "
        "system administrators.",
    )
    message = forms.CharField(
        label="Your message",
        widget=forms.Textarea(attrs={"rows": 6}),
        help_text="What you were doing, what happened and what you expected. Please leave out personal information such as customers' "
        "names, addresses or account numbers.",
    )

    private = forms.BooleanField(label="Keep this from my organization's administrators", required=False)

    screenshot = forms.FileField(
        label="Image file",
        required=False,
        widget=forms.FileInput(attrs={"accept": "image/png,image/jpeg"}),
    )
    screenshot_description = forms.CharField(
        label="What the screenshot shows (optional)",
        required=False,
        max_length=1000,
        widget=forms.Textarea(attrs={"rows": 2}),
        help_text="Read out in place of the image to people who use a screen reader. Say what it shows and what you marked on it.",
    )
    # Filled in by the screenshot editor (feedback/annotate.js): the marks drawn, as JSON, and "1" when it was taken from the page.
    marks = forms.CharField(widget=forms.HiddenInput, required=False, max_length=200_000)
    captured = forms.CharField(widget=forms.HiddenInput, required=False, max_length=1)

    MESSAGE_FIELDS = ("kind", "message", "private")  # with "page", a hidden field written on its own
    SCREENSHOT_FIELDS = ("screenshot", "screenshot_description", "marks", "captured")

    def __init__(self, *args, organisation=None, **kwargs):
        super().__init__(*args, **kwargs)
        if organisation is None:  # signed out, or acting for no organization: nobody to keep it from
            del self.fields["private"]
        else:
            self.fields["private"].label = f"Keep this from {organisation.code}'s administrators"
            self.fields["private"].help_text = (
                f"{organisation.code}'s administrators can read their members' questions, problems and accessibility barriers, "
                "so they can help. They never read ideas, comments or security concerns."
            )
        self.fields["message"].max_length = settings.CEDARS_FEEDBACK_MAX_CHARS
        self.fields["message"].widget.attrs["maxlength"] = str(settings.CEDARS_FEEDBACK_MAX_CHARS)
        self.fields["screenshot"].help_text = (
            f"A PNG or JPEG picture of the page, at most {settings.CEDARS_FEEDBACK_SCREENSHOT_MB} MB. Cover anything personal before you "
            "send it."
        )

    def message_fields(self):
        return [self[name] for name in self.MESSAGE_FIELDS if name in self.fields]

    def clean_screenshot(self):
        """The image's bytes, checked and with the text a file can carry removed (screenshots.check), or None."""
        from django.core.exceptions import ValidationError

        from . import screenshots

        file = self.cleaned_data.get("screenshot")
        if not file:
            return None
        try:
            return screenshots.check(screenshots.read(file)).data
        except screenshots.ScreenshotRefused as e:
            raise ValidationError(str(e)) from e


class CloseForm(forms.Form):
    note = forms.CharField(label="What was done (optional)", required=False, widget=forms.Textarea(attrs={"rows": 2}), max_length=2000)


class ReopenForm(forms.Form):
    reason = forms.CharField(label="Reason", max_length=500)


class ReplyForm(forms.Form):
    body = forms.CharField(label="Your reply", widget=forms.Textarea(attrs={"rows": 4}))

    def __init__(self, *args, label: str = "", help_text: str = "", **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["body"].widget.attrs["maxlength"] = str(settings.CEDARS_FEEDBACK_MAX_CHARS)
        if label:
            self.fields["body"].label = label
        self.fields["body"].help_text = help_text
