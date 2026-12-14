def is_app_owner(app, user):
    owner_email = str(app.config.get("APP_OWNER_EMAIL") or "").strip().casefold()
    user_email = str(getattr(user, "email", "") or "").strip().casefold()
    return bool(
        owner_email
        and user_email
        and user_email == owner_email
        and getattr(user, "email_verified", False)
    )
