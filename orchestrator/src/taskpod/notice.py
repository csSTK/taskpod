"""The usage notice (BUILD_SPEC section 2). The README and NOTES.txt carry the same words;
tests/test_notice.py checks that all three match."""

USAGE_NOTICE = (
    "This tool is for one team or one person per installation.",
    "Each user signs in with their own Claude seat and saves only their own token.",
    "Sharing one token between people is not allowed.",
    "Offering this tool as a hosted service to third parties is prohibited by its licence and, "
    "as we understand them, by Anthropic's terms for subscription logins.",
)
