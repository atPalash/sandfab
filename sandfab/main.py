from sandfab import config
from sandfab.web.app import create_app


def main() -> None:
    import uvicorn

    # Use CPython's asyncio loop rather than uvloop: uvloop runs preexec_fn
    # before dup2-ing the PTY slave onto fd 0, breaking TIOCSCTTY in PtySession.
    uvicorn.run(
        create_app(),
        host="0.0.0.0",
        port=config.PORT,
        loop="asyncio",
        log_level="info",
    )


if __name__ == "__main__":
    main()
