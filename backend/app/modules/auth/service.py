"""Business logic for authentication — registration, login, tokens, invites."""

import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID

from fastapi import Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import (
    AccountBannedException,
    AccountDeactivatedException,
    AccountSuspendedException,
    AlreadyExistsException,
    InvalidCredentialsException,
    InvalidCurrentPasswordException,
    RefreshTokenMissing,
    RevokedTokenException,
    TokenAlreadyUsedException,
    TokenExpiredException,
    TokenInvalidException,
    VerificationTokenExpiredException,
)
from app.modules.auth.jwt_handler import (
    _create_access_token,
    create_token_pair,
    decode_refresh_token,
)
from app.modules.auth.password_policy import (
    must_change_password,
    set_must_change_password,
)
from app.modules.auth.repository import AuthRepository
from app.modules.auth.schemas import (
    AuthResponse,
    ChangePasswordRequest,
    LoginRequest,
    MessageResponse,
    RegisterRequest,
    UserResponse,
)
from app.modules.auth.security import (
    generate_token,
    hash_password,
    hash_token,
    verify_password,
)
from app.modules.users.enums import AccountStatus, UserRole
from app.modules.users.repository import UserRepository

logger = logging.getLogger(__name__)


class AuthService:
    """Handles registration, login, token refresh, and logout business logic."""

    def __init__(self, db: AsyncSession):
        """Initialise the service with an async database session."""
        self._db = db
        self._user_repo = UserRepository(db)
        self._auth_repo = AuthRepository(db)

    @staticmethod
    def _build_user_response(
        user, organization=None, must_change_password: bool = False
    ) -> UserResponse:
        """Build a UserResponse, populating is_profile_complete for employers.

        organization must be passed explicitly when the relationship may
        not be loaded on the user object (e.g. immediately after create_user).
        When None is passed for an EMPLOYER, is_profile_complete defaults to False.
        ``must_change_password`` comes from the caller (the flag is not a model
        attribute, see ``password_policy``).
        """
        is_profile_complete = None
        if user.role == "EMPLOYER":
            if organization is not None:
                is_profile_complete = organization.is_profile_complete
            else:
                # Try the already-loaded relationship; if not loaded, default False
                # to avoid triggering async lazy-load outside a coroutine.
                try:
                    org = user.__dict__.get("organization")
                    is_profile_complete = org.is_profile_complete if org else False
                except Exception:
                    is_profile_complete = False

        return UserResponse(
            id=user.id,
            first_name=user.first_name,
            last_name=user.last_name,
            email=user.email,
            role=user.role,
            account_status=user.account_status,
            is_profile_complete=is_profile_complete,
            organization_role=user.organization_role,
            must_change_password=must_change_password,
        )

    async def register_user(self, data: RegisterRequest, response: Response):
        """Register a new user and return an auth response with token pair.

        Raises:
            AlreadyExistsException: If the email or phone number is already taken.

        """
        logger.info("Registering user...")

        # Check if email already exists
        email = data.email

        user = await self._user_repo.get_user_by_email(email)

        if user:
            raise AlreadyExistsException(message="Email address already exist")

        # Check if phone number already exists
        phone_number = data.phone_number

        user = await self._user_repo.get_user_by_phone(phone_number)

        if user:
            raise AlreadyExistsException(message="Phone number already exist")

        # Hash password and build user data — account starts as PENDING_VERIFICATION
        user = await self._user_repo.create_user(
            {
                "first_name": data.first_name,
                "last_name": data.last_name,
                "email": data.email,
                "phone_number": data.phone_number,
                "password_hash": hash_password(data.password),
                "role": data.role.value,
                "cv_sharing_consent": data.cv_sharing_consent,
            }
        )

        logger.info(f"User registered successfully with email: {user.email}")

        # Generate token then dispatch email task — always, regardless of stub mode.
        # In stub mode, StubEmailService logs the full verification link to console.
        # In production, ResendEmailService sends the real email.
        verification_token = await self.create_verification_token(user.id)
        next_url = "/employer/onboarding" if user.role == "EMPLOYER" else None
        from app.modules.applications.tasks import (
            send_verification_email as send_verification_email_task,
        )

        send_verification_email_task.delay(verification_token, user.email, next_url)

        token_pair = create_token_pair(user.id, user.role)

        # set cookie
        response.set_cookie(
            key="refresh_token",
            value=token_pair["refresh_token"],
            httponly=True,
            secure=settings.cookie_secure,
            samesite="lax",
            max_age=settings.refresh_token_expire_days * 24 * 60 * 60,
        )

        # Store refresh token
        await self._auth_repo.create_refresh_token(
            user.id,
            token_pair["refresh_token"],
            datetime.now(UTC) + timedelta(days=settings.refresh_token_expire_days),
        )

        # Explicitly commit everything
        await self._db.commit()

        return AuthResponse(
            user=self._build_user_response(user),
            access_token=token_pair["access_token"],
            token_type=token_pair["token_type"],
            verification_token=verification_token if settings.email_stub_mode else None,
        )

    async def login_user(self, data: LoginRequest, response: Response):
        """Authenticate a user and return an auth response with a fresh token pair.

        Raises:
            InvalidCredentialsException: If the email is unknown or password is wrong.
            AccountSuspendedException: If the account is suspended.
            AccountBannedException: If the account is banned.

        """
        logger.info("Logging in user...")

        user = await self._user_repo.get_user_by_email(data.email)

        if not user or not verify_password(data.password, user.password_hash):
            raise InvalidCredentialsException()

        if user.account_status == AccountStatus.SUSPENDED.value:
            raise AccountSuspendedException()

        if user.account_status == AccountStatus.BANNED.value:
            raise AccountBannedException()

        if user.account_status == AccountStatus.DEACTIVATED.value:
            raise AccountDeactivatedException()

        user.last_login_at = datetime.now(UTC)

        password_change_required = await must_change_password(self._db, user.id)
        token_pair = create_token_pair(
            user.id, user.role, must_change_password=password_change_required
        )

        # set cookie
        response.set_cookie(
            key="refresh_token",
            value=token_pair["refresh_token"],
            httponly=True,
            secure=settings.cookie_secure,
            samesite="lax",
            max_age=settings.refresh_token_expire_days * 24 * 60 * 60,
        )

        await self._auth_repo.create_refresh_token(
            user.id,
            token_pair["refresh_token"],
            datetime.now(UTC) + timedelta(days=settings.refresh_token_expire_days),
        )

        # Explicit commit
        await self._db.commit()

        return AuthResponse(
            user=self._build_user_response(
                user,
                organization=getattr(user, "__dict__", {}).get("organization"),
                must_change_password=password_change_required,
            ),
            access_token=token_pair["access_token"],
            token_type=token_pair["token_type"],
            must_change_password=password_change_required,
        )

    async def change_password(
        self, user, data: ChangePasswordRequest, response: Response
    ) -> AuthResponse:
        """Replace the user's password and start a fresh session.

        Clears the must-change flag, revokes every refresh token issued before
        (a session opened with the old password must not keep working), and
        returns a new token pair that carries no "must change password" mark.

        Raises:
            InvalidCurrentPasswordException: If the current password is wrong.

        """
        if not verify_password(data.current_password, user.password_hash):
            raise InvalidCurrentPasswordException()

        user.password_hash = hash_password(data.new_password)
        await set_must_change_password(self._db, user.id, False)
        await self._auth_repo.revoke_all_refresh_tokens(user.id)

        token_pair = create_token_pair(user.id, user.role)
        response.set_cookie(
            key="refresh_token",
            value=token_pair["refresh_token"],
            httponly=True,
            secure=settings.cookie_secure,
            samesite="lax",
            max_age=settings.refresh_token_expire_days * 24 * 60 * 60,
        )
        await self._auth_repo.create_refresh_token(
            user.id,
            token_pair["refresh_token"],
            datetime.now(UTC) + timedelta(days=settings.refresh_token_expire_days),
        )
        await self._db.commit()

        return AuthResponse(
            user=self._build_user_response(
                user, organization=getattr(user, "__dict__", {}).get("organization")
            ),
            access_token=token_pair["access_token"],
            token_type=token_pair["token_type"],
            must_change_password=False,
        )

    async def refresh_access_token(self, token: str) -> dict:
        """Issue a new access token from a valid, non-revoked refresh token.

        Raises:
            TokenInvalidException: If the token is not found or the user no longer exists.
            RevokedTokenException: If the token has already been revoked.
            TokenExpiredException: If the token's expiry has passed.

        """
        if not token:
            raise RefreshTokenMissing()

        token_record = await self._auth_repo.get_refresh_token(token)

        if not token_record:
            raise TokenInvalidException()

        if token_record.is_revoked:
            raise RevokedTokenException()

        if token_record.expires_at.replace(tzinfo=UTC) < datetime.now(UTC):
            raise TokenExpiredException()

        payload = decode_refresh_token(token)

        user = await self._user_repo.get_user_by_id(UUID(payload.sub))

        if not user:
            raise TokenInvalidException()

        # Read the flag again, so refreshing never sheds the mark.
        password_change_required = await must_change_password(self._db, user.id)
        new_access_token = _create_access_token(
            {
                "sub": payload.sub,
                "role": payload.role,
            },
            must_change_password=password_change_required,
        )

        return {
            "access_token": new_access_token,
            "token_type": "bearer",
            "must_change_password": password_change_required,
        }

    async def revoke_refresh_token(self, token: str) -> None:
        """Revoke a refresh token, effectively logging the user out.

        Raises:
            TokenInvalidException: If the token is not found.
            RevokedTokenException: If the token was already revoked.

        """
        token_record = await self._auth_repo.get_refresh_token(token)

        if not token_record:
            raise TokenInvalidException()

        if token_record.is_revoked:
            raise RevokedTokenException()

        await self._auth_repo.revoke_refresh_token(token)

        await self._db.commit()

    async def create_verification_token(self, user_id: UUID) -> str:
        """Generate, hash, and store a new email verification token for the user.

        Invalidates any existing unused tokens before creating the new one.

        Returns:
            The raw (unhashed) token string to include in the verification link.

        """
        raw_token = generate_token()
        hashed_token = hash_token(raw_token)
        await self._auth_repo.create_verification_token(
            user_id,
            hashed_token,
            datetime.now(UTC)
            + timedelta(hours=settings.email_verification_token_expiry),
        )
        await self._db.commit()
        return raw_token

    async def get_verification_token(self, raw_token: str):
        """Look up and validate a verification token by its raw value."""
        hashed = hash_token(raw_token)
        token_record = await self._auth_repo.get_verification_token(hashed)
        if not token_record:
            raise TokenInvalidException()

        if token_record.is_used:
            raise TokenAlreadyUsedException()

        if token_record.expires_at.replace(tzinfo=UTC) < datetime.now(UTC):
            raise VerificationTokenExpiredException()

        return token_record

    async def mark_token_used(self, token) -> None:
        """Mark a verification token as used. Caller is responsible for committing."""
        await self._auth_repo.mark_token_used(token)

    async def verify_email(
        self, token: str, switch_role: str | None = None
    ) -> MessageResponse:
        """Verify a user's email using the raw token from the verification link.

        ``switch_role`` lets a user correct a role they picked by mistake at
        signup ("I meant to sign up as a job seeker, not an employer") straight
        from the verification email, without needing to log in first. It is only
        honoured while the account is still PENDING_VERIFICATION. That means
        it has never been used, so there are no jobs, applications, or
        organization data to orphan by flipping the role. Possession of the
        single-use verification token is the authentication.
        """
        token_record = await self.get_verification_token(token)

        await self.mark_token_used(token_record)

        user = await self._user_repo.get_user_by_id(token_record.user_id)

        role_changed = False
        if switch_role:
            target = switch_role.upper()
            if target not in (UserRole.CANDIDATE.value, UserRole.EMPLOYER.value):
                raise TokenInvalidException()
            # Never let a token flip an admin, and never rewrite the role of an
            # account that has already been activated and used.
            if (
                user.role != UserRole.ADMIN.value
                and user.account_status == AccountStatus.PENDING_VERIFICATION.value
                and user.role != target
            ):
                logger.info(
                    "Correcting role for user %s: %s -> %s (self-service via "
                    "verification link)",
                    user.id,
                    user.role,
                    target,
                )
                user.role = target
                role_changed = True

                # A role isn't just a string on User. CANDIDATE implies a
                # CandidateProfile row (every candidate-only endpoint looks
                # one up and 500s if it's missing), and EMPLOYER implies an
                # Organization. Provision whichever the new role needs, the
                # same way fresh registration does, so the account isn't
                # left half-migrated.
                if target == UserRole.CANDIDATE.value:
                    from app.modules.candidates.repository import CandidateRepository

                    existing_profile = await CandidateRepository(
                        self._db
                    ).get_by_user_id(user.id)
                    if not existing_profile:
                        await self._user_repo.provision_candidate_profile(user)
                elif target == UserRole.EMPLOYER.value and not user.organization_id:
                    await self._user_repo.provision_organization(user)

        user.account_status = AccountStatus.ACTIVE.value
        user.email_verified = True
        user.email_verified_at = datetime.now(UTC)

        await self._db.commit()

        # Read before linking: a failed link rolls back, which expires the user object.
        role = user.role
        if role == UserRole.CANDIDATE.value:
            await self._link_imported_cvs(user)

        if role_changed:
            return MessageResponse(
                message=f"Email verified. Your account is now a {role.lower()} account"
            )
        return MessageResponse(message="Email verified successfully")

    async def _link_imported_cvs(self, user) -> None:
        """Link the CVs Elevare already holds of this newly verified candidate to their account
        (talent_pool/person_links.py). Never fails the verification, which is already saved: a
        copy missed here is linked when the candidate's screens next ask for their offers."""
        from app.modules.candidates.repository import CandidateRepository
        from app.modules.talent_pool.person_links import link_for_candidate

        try:
            profile = await CandidateRepository(self._db).get_by_user_id(user.id)
            if profile is not None and await link_for_candidate(self._db, user, profile.id):
                await self._db.commit()
        except Exception:
            logger.exception("Could not link imported CVs to candidate %s", user.id)
            await self._db.rollback()

    async def create_invite(
        self,
        email: str,
        role: str,
        admin_id: UUID,
        organization_id: UUID | None = None,
    ) -> str:
        """Create an invite token for a new employer account, or a teammate
        invite into an existing organization when `organization_id` is set.

        Revokes any existing unused invite for this email first, so
        creating an invite twice doesn't leave duplicate unused rows.

        Raises:
            AlreadyExistsException: If a user with that email already exists.

        """
        user = await self._user_repo.get_user_by_email(email)
        if user:
            raise AlreadyExistsException(
                message="A user with this email already exists"
            )

        existing_invite = await self._auth_repo.get_invite_token_by_email(email)
        if existing_invite:
            await self._auth_repo.revoke_invite_token(existing_invite)

        raw_token = generate_token()
        hashed_token = hash_token(raw_token)

        await self._auth_repo.create_invite(
            email=email,
            role=role,
            hashed_token=hashed_token,
            expires_at=datetime.now(UTC) + timedelta(days=settings.invite_expiry),
            admin_id=admin_id,
            organization_id=organization_id,
        )

        await self._db.commit()

        company_name = None
        if organization_id is not None:
            from app.modules.users.models import Organization

            organization = await self._db.get(Organization, organization_id)
            company_name = organization.company_name if organization else None

        invite_link = f"{settings.app_url}/invite/accept?token={raw_token}"
        from app.core.email import get_email_service

        email_service = get_email_service()
        await email_service.send_invite_email(email, invite_link, company_name)

        if settings.email_stub_mode:
            logger.info(f"Invite token (stub mode): {raw_token}")

        return raw_token

    async def resend_invite(self, token: str, admin_id: UUID) -> str:
        """Invalidate an existing invite and issue a new one.

        Raises:
            TokenInvalidException: If the token does not exist.

        """
        old_invite = await self._auth_repo.get_invite_token(token)
        if not old_invite:
            raise TokenInvalidException()

        await self._auth_repo.revoke_invite_token(old_invite)

        new_raw_token = await self.create_invite(
            email=old_invite.email,
            role=old_invite.role,
            admin_id=admin_id,
            organization_id=old_invite.organization_id,
        )

        return new_raw_token

    async def accept_invite(self, token: str, data, response) -> AuthResponse:
        """Accept an invite to join the platform.

        Validates the token, registers the user with the invited role and
        ACTIVE status, then returns a full auth response with tokens. If
        the invite carries an organization_id, the new user joins that
        Organization as a MEMBER instead of getting a fresh one.

        Raises:
            TokenInvalidException: If the token does not exist.
            VerificationTokenExpiredException: If the token has expired.
            TokenAlreadyUsedException: If the token was already used.

        """
        invite = await self._auth_repo.get_invite_token(token)
        if not invite:
            raise TokenInvalidException()

        if invite.expires_at.replace(tzinfo=UTC) < datetime.now(UTC):
            raise VerificationTokenExpiredException()

        if invite.is_used:
            raise TokenAlreadyUsedException()

        await self._auth_repo.revoke_invite_token(invite)

        # Check if a user with that email already exists
        existing_user = await self._user_repo.get_user_by_email(invite.email)
        if existing_user:
            raise AlreadyExistsException(
                message="An account with this email already exists. Contact support to resolve."
            )

        # register user
        logger.info(f"Registering {invite.email} as {invite.role}")

        user = await self._user_repo.create_user(
            {
                "first_name": data.first_name,
                "last_name": data.last_name,
                "email": invite.email,
                "phone_number": data.phone_number,
                "password_hash": hash_password(data.password),
                "role": invite.role,
                "account_status": AccountStatus.ACTIVE.value,
                "email_verified": True,
                "email_verified_at": datetime.now(UTC),
                "organization_id": invite.organization_id,
                "invited_by_id": invite.invited_by,
            }
        )

        logger.info("Client successfully registered with invite")

        token_pair = create_token_pair(user.id, invite.role)

        response.set_cookie(
            key="refresh_token",
            value=token_pair["refresh_token"],
            httponly=True,
            secure=settings.cookie_secure,
            samesite="lax",
            max_age=settings.refresh_token_expire_days * 24 * 60 * 60,
        )

        # Store refresh token
        await self._auth_repo.create_refresh_token(
            user.id,
            token_pair["refresh_token"],
            datetime.now(UTC) + timedelta(days=settings.refresh_token_expire_days),
        )

        # Explicitly commit everything
        await self._db.commit()

        # A teammate joining an already-verified org needs is_profile_complete
        # reflected correctly, not defaulted to False — load it explicitly.
        organization = None
        if invite.organization_id is not None:
            organization = await self._user_repo.get_employer_profile(user.id)

        return AuthResponse(
            user=self._build_user_response(user, organization=organization),
            access_token=token_pair["access_token"],
            token_type=token_pair["token_type"],
        )
