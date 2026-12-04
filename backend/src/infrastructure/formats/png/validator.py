"""PNG decoded-size bounds used by the stream validator."""

def png_decoded_size(width: int, height: int, bit_depth: int,
                     color_type: int, interlace: int) -> int:
    """Calculate the bounded decompressed scanline size, including Adam7."""
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[color_type]
    bits_per_pixel = channels * bit_depth
    if not interlace:
        return ((width * bits_per_pixel + 7) // 8 + 1) * height

    passes = (
        (0, 0, 8, 8), (4, 0, 8, 8), (0, 4, 4, 8), (2, 0, 4, 4),
        (0, 2, 2, 4), (1, 0, 2, 2), (0, 1, 1, 2),
    )
    total = 0
    for x_start, y_start, x_step, y_step in passes:
        pass_width = max(0, (width - x_start + x_step - 1) // x_step)
        pass_height = max(0, (height - y_start + y_step - 1) // y_step)
        if pass_width and pass_height:
            row_bytes = (pass_width * bits_per_pixel + 7) // 8
            total += (row_bytes + 1) * pass_height
    return total
