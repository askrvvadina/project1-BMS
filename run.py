from app import create_app

app = create_app()


if __name__ == "__main__":
    if app.config["ENVIRONMENT"] == "production":
        raise SystemExit("Start production with Waitress and wsgi:app.")
    app.run(host="0.0.0.0", port=5000, debug=False, use_reloader=False)
