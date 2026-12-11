import pydantic
from app.services.utils import FieldWithUIOptions, GlobalUISchemaOptions
from .core import AuthActionConfiguration, PullActionConfiguration, ExecutableActionMixin


class AuthenticateConfig(AuthActionConfiguration, ExecutableActionMixin):
    username: str = pydantic.Field(..., title = "Username", description = "Username for Bluetrax account")
    apikey: pydantic.SecretStr = pydantic.Field(..., title = "Bluetrax API Key", 
                                description = "A special API key that is required for accessing the Bluetrax API.",
                                format="password")

    ui_global_options: GlobalUISchemaOptions = GlobalUISchemaOptions(
        order=[
            "username",
            "apikey",
        ],
    )


# The subject type Bluetrax positions have always carried.
DEFAULT_SUBJECT_TYPE = "vehicle"


class PullEventsConfig(PullActionConfiguration):
    subject_type: str = pydantic.Field(
        DEFAULT_SUBJECT_TYPE,
        title="Subject type",
        description=(
            "The EarthRanger subject type given to vehicles seen for the first time, for example car "
            "or truck. Defaults to vehicle. Vehicles already in EarthRanger keep their type."
        ),
    )

    @pydantic.validator("subject_type", pre=True)
    def _blank_subject_type_is_the_default(cls, value):
        if isinstance(value, str):
            value = value.strip()
        return value or DEFAULT_SUBJECT_TYPE