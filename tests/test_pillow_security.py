"""Regression coverage for the upstream Pillow CVE-2026-137940 fix."""

from PIL import Image, ImageMath, __version__


def test_pillow_is_pinned_to_the_upstream_patched_revision():
    # The pinned upstream commit f1d7ae17507a9131ee5f7599dd045a6ef4d40e08
    # reports this development version and contains the ImageMath overflow fix.
    assert __version__ == "13.1.0.dev0"


def test_imagemath_int32_min_division_and_modulo_do_not_overflow():
    dividend = Image.new("I", (1, 1), -(2**31))
    divisor = Image.new("I", (1, 1), -1)

    quotient = ImageMath.lambda_eval(
        lambda args: args["dividend"] / args["divisor"],
        dividend=dividend,
        divisor=divisor,
    )
    remainder = ImageMath.lambda_eval(
        lambda args: args["dividend"] % args["divisor"],
        dividend=dividend,
        divisor=divisor,
    )

    assert quotient.mode == "I"
    assert quotient.getpixel((0, 0)) == -(2**31)
    assert remainder.mode == "I"
    assert remainder.getpixel((0, 0)) == 0
