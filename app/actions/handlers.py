import hashlib
import httpx
import logging
from datetime import datetime, timezone, timedelta
from app.actions.configurations import DEFAULT_SUBJECT_TYPE, AuthenticateConfig, PullEventsConfig
from app.services.activity_logger import activity_logger, log_action_activity
from app.services.action_scheduler import crontab_schedule
from app.services.gundi import send_observations_to_gundi
from app.services.state import IntegrationStateManager
from app.services.errors import ConfigurationNotFound, ConfigurationValidationError, IntegrationAuthError
from app.services.utils import find_config_for_action
from gundi_core.schemas.v2 import Integration
from pydantic import BaseModel, parse_obj_as
from typing import List, Optional, Iterable, Generator, Any
from aiolimiter import AsyncLimiter
from gundi_core.events import (
    LogLevel,
    IntegrationActionCustomLog)

from app.bluetrax_v202503 import authenticate, get_fleet_current_locations, \
    get_vehicle_history, CurrentLocation, HistoryItem, LoginResponse, \
    BluetraxLoginRejected, REJECTED_LOGIN_STATUSES


logger = logging.getLogger(__name__)

# How long scheduled pulls stay quiet after Bluetrax rejects the saved
# credentials. The pull runs every 5 minutes and rejected credentials do not
# fix themselves, so without this the activity log gets an ERROR per run.
# One login attempt, and one ERROR, per window; saving different credentials
# ends the pause at once (see credentials_fingerprint).
LOGIN_REJECTED_PAUSE_SECONDS = 60 * 60
state_manager = IntegrationStateManager()


def credentials_fingerprint(auth_config: AuthenticateConfig) -> str:
    """Identifies a username and API key pair without storing either, so a
    pause for rejected credentials applies only to the pair that was rejected."""
    material = f"{auth_config.username}\0{auth_config.apikey.get_secret_value()}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def auth_cache_ttl_seconds(auth: LoginResponse) -> int:
    """How long a cached login response stays usable: the token's remaining
    life, less a 15s margin so we never hand out a token that expires in
    flight."""
    remaining = auth.tokenxpiry - datetime.now(tz=timezone.utc) - timedelta(seconds=15)
    return int(remaining.total_seconds())


def get_auth_config(integration):
    # Look for the login credentials, needed for any action
    auth_config = find_config_for_action(
        configurations=integration.configurations,
        action_id="auth"
    )
    if not auth_config:
        raise ConfigurationNotFound(
            f"Authentication settings for integration {str(integration.id)} "
            f"are missing. Please fix the integration setup in the portal."
        )
    return AuthenticateConfig.parse_obj(auth_config.data)


async def action_auth(integration:Integration, action_config: AuthenticateConfig) -> dict:
    logger.info(f"Executing auth action with integration {integration} and action_config {action_config}...")

    try:
        # Ignore cached credentials, because this action is meant for validating configuration.
        auth = await authenticate(username=action_config.username, apikey=action_config.apikey.get_secret_value())
        await state_manager.set_state(integration_id=integration.id, action_id='auth', state=auth.dict(),
                                      ttl_seconds=auth_cache_ttl_seconds(auth))

        return {"valid_credentials": True}

    except httpx.HTTPStatusError as e:
        # Bluetrax answers a rejected username or API key with 400
        # ("Invalid Credentials"). Any other status means Bluetrax didn't
        # answer the sign-in properly, so it's reported as an error, the same
        # as a timeout or a connection that never opened.
        if e.response.status_code in REJECTED_LOGIN_STATUSES:
            return {"valid_credentials": False, "status_code": e.response.status_code}
        raise


@crontab_schedule("*/5 * * * *")
@activity_logger()
async def action_pull_observations(integration:Integration, action_config: PullEventsConfig) -> dict:
    logger.info(f"Executing pull_observations action with integration {integration} and action_config {action_config}...")

    rate_limiter = AsyncLimiter(max_rate=1, time_period=10)
    
    if paused := await state_manager.get_state(
        integration_id=integration.id,
        action_id='pull_observations_quiet'
    ):
        rejected_credentials = paused.pop('credentials', None)
        if rejected_credentials and rejected_credentials != credentials_fingerprint(get_auth_config(integration)):
            # The pause was for credentials that have since been replaced.
            logger.info("Credentials changed since the login was rejected, resuming pull observations.")
            await state_manager.delete_state(integration_id=integration.id, action_id='pull_observations_quiet')
        else:
            logger.info(f"Pull observations action is paused: {paused}")
            return paused

    auth = None
    if saved_loginresponse := await state_manager.get_state(
        integration_id=integration.id,
        action_id='auth'
    ):
        auth = LoginResponse.parse_obj(saved_loginresponse)

    try:
        async with rate_limiter:

            if not auth:
                auth_config = get_auth_config(integration)
                auth = await authenticate(username=auth_config.username, apikey=auth_config.apikey.get_secret_value())
                await state_manager.set_state(integration_id=integration.id, action_id='auth', state=auth.dict(),
                                              ttl_seconds=auth_cache_ttl_seconds(auth))

            currentLocations = await get_fleet_current_locations(token=auth.token)

        observations = [
            transform_current_location(item, subject_type=action_config.subject_type)
            for item in currentLocations.data
        ]

        await send_observations_to_gundi(list(observations), integration_id=integration.id)
        
        # accumulator = []
        # for item in currentLocations.data:
        #     async with rate_limiter:
        #         historyLocations = await get_vehicle_history(
        #             token=auth.token,
        #             reg_no=item.reg_no,
        #             start_date=datetime.now(tz=timezone.utc) - timedelta(minutes=10),
        #             end_date=datetime.now(tz=timezone.utc)
        #         )

        #     accumulator.extend([transform_history_item(item) for item in historyLocations.data])
        # if accumulator:
        #     await send_observations_to_gundi(accumulator, integration_id=integration.id)

    except BluetraxLoginRejected as e:
        # Bluetrax refused the saved username or API key. Report it once as
        # an authentication failure, then stay quiet until the pause expires
        # or the credentials are changed.
        reason = e.reason[:200] or "the username or API key is not valid"
        logger.warning(
            f"Bluetrax rejected the login for integration {integration.id} "
            f"(HTTP {e.response.status_code}: {reason}). "
            f"Pausing pulls for {LOGIN_REJECTED_PAUSE_SECONDS} s."
        )
        await state_manager.set_state(
            integration_id=integration.id, action_id='pull_observations_quiet',
            state={
                'paused': True,
                'reason': 'Bluetrax rejected the saved credentials.',
                'credentials': credentials_fingerprint(auth_config),
            },
            ttl_seconds=LOGIN_REJECTED_PAUSE_SECONDS,
        )
        raise IntegrationAuthError(
            f"Bluetrax rejected the login: {reason}. Check the username and API key.",
            status_code=e.response.status_code,
        ) from e

    except httpx.HTTPStatusError as e:
        if e.response.status_code == 403:
            logger.warning(f'Request was forbidden, pausing requests for 1 hour. Reason is: {e.response.text}')

            await log_action_activity(
                integration_id=integration.id,
                action_id='pull_observations',
                title="Pull observations action was paused",
                level=LogLevel.WARNING,
                data={
                    "message": "Request was forbidden, pausing requests for 1 hour.",
                    "status_code": e.response.status_code,
                    "reason": e.response.text[:200]
                }
            )

            await state_manager.set_state(integration_id=integration.id, action_id='pull_observations_quiet', 
                                          state={'paused': True, 'reason': e.response.text}, ttl_seconds=60*60)
        raise e
    
    return {'finished': True}


def transform_current_location(item: CurrentLocation, subject_type: str = DEFAULT_SUBJECT_TYPE):
    return {
        "source_name": item.reg_no,
        "source": item.unit_id,
        "type": "tracking-device",
        "subject_type": subject_type,
        "recorded_at": item.fixtime,
        "location": {
            "lat": item.latitude,
            "lon": item.longitude
        },
        "additional": {
            "speed_kmph": item.speed,
            "location": item.location,
            "course": item.course,
            "device_timezone": item.device_timezone,
            "unit_id": item.unit_id,
            "_from": "current_location"
        }
    }


def transform_history_item(item: HistoryItem, subject_type: str = DEFAULT_SUBJECT_TYPE):
    return {
        "source_name": item.reg_no,
        "source": item.unit_id,
        "type": "tracking-device",
        "subject_type": subject_type,
        "recorded_at": item.fixtime,
        "location": {
            "lat": item.latitude,
            "lon": item.longitude
        },
        "additional": {
            "speed_kmph": item.speed,
            "location": item.location,
            "driver": item.driver,
            "course": item.course,
            "device_timezone": item.device_timezone,
            "unit_id": item.unit_id,
            "_from": "history_item"
        }
    }


