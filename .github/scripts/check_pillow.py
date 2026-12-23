"""Verify Pillow's integer image arithmetic matches upstream PR 10641."""
from PIL import Image, ImageMath

with Image.new("I", (2, 1)) as image:
    image.putdata([-(2**31), 7])
    quotient = ImageMath.lambda_eval(lambda args: args["image"] / -1, image=image)
    remainder = ImageMath.lambda_eval(lambda args: args["image"] % -1, image=image)
    assert list(quotient.get_flattened_data()) == [-(2**31), -7]
    assert list(remainder.get_flattened_data()) == [0, 0]
