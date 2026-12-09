# Runs the find-eye.py filters on every image in hurricane_eye_pairs/raw and
# compares the found eye with the red circle in the matching marked image.
#
# The marked centre is where the red crosshair lines cross (the row and column
# with the most red pixels). A "hit" is a found eye inside the circle, give or
# take HIT_TOLERANCE_PX.
#
# Prints the stats and shows the 5 worst on screen, and saves every result to
# data/eye_comparison.csv.
#
# Run with:  python compare-eyes.py   (Anaconda's python, which has scipy)

import csv
import importlib.util
import os

import matplotlib.pyplot as plt
import numpy as np
from scipy import ndimage

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PAIRS_DIR = os.path.join(SCRIPT_DIR, "..", "..", "Hurricane Data", "hurricane_eye_pairs")
RAW_DIR = os.path.join(PAIRS_DIR, "raw")
MARKED_DIR = os.path.join(PAIRS_DIR, "marked")
RESULTS_CSV = os.path.join(SCRIPT_DIR, "data", "eye_comparison.csv")

HIT_TOLERANCE_PX = 3    # also a hit if this close to the circle edge
NUM_WORST = 10          # how many worst misses to print
NUM_SHOWN = 5           # how many worst misses to show on screen

# Use the filter settings from find-eye.py (hyphen in the name, so import by path)
_spec = importlib.util.spec_from_file_location("find_eye", os.path.join(SCRIPT_DIR, "find-eye.py"))
settings = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(settings)


def find_eye(path):
    """Same filters as find-eye.py. Returns (row, col) of the eye."""
    grey = plt.imread(path).astype(float)   # raw PNGs are greyscale, 0..1
    light = ndimage.gaussian_filter(grey, settings.LIGHT_SIGMA)
    wide = ndimage.gaussian_filter(grey, settings.WIDE_SIGMA)
    score = np.where(wide > settings.CLOUD_FRACTION * wide.max(), wide - light, 0)
    return np.unravel_index(np.argmax(score), score.shape)


def marked_eye(path):
    """Returns (row, col, radius) of the red circle in a marked image."""
    image = plt.imread(path)
    red = (image[:, :, 0] > 0.9) & (image[:, :, 1] < 0.1) & (image[:, :, 2] < 0.1)
    row = np.argmax(red.sum(axis=1))    # horizontal crosshair line
    col = np.argmax(red.sum(axis=0))    # vertical crosshair line
    rows, cols = np.where(red)
    circle = (abs(rows - row) > 1) & (abs(cols - col) > 1)   # red pixels off the lines
    radius = np.median(np.hypot(rows[circle] - row, cols[circle] - col))
    return row, col, radius


def main():
    results = []
    for name in sorted(os.listdir(RAW_DIR)):
        found_row, found_col = find_eye(os.path.join(RAW_DIR, name))
        mark_row, mark_col, radius = marked_eye(os.path.join(MARKED_DIR, name))
        distance = np.hypot(found_row - mark_row, found_col - mark_col)
        results.append({
            "image": name,
            "found_x": found_col, "found_y": found_row,
            "marked_x": mark_col, "marked_y": mark_row,
            "distance_px": round(distance, 2),
            "hit": distance <= radius + HIT_TOLERANCE_PX,
        })

    with open(RESULTS_CSV, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(results[0]))
        writer.writeheader()
        writer.writerows(results)

    distances = np.array([r["distance_px"] for r in results])
    hits = np.array([r["hit"] for r in results])
    print(f"Compared {len(results)} pairs")
    print(f"Hit rate: {hits.mean():.1%}")
    print(f"Distance (px): mean {distances.mean():.1f}, median {np.median(distances):.1f}, "
        f"90th percentile {np.percentile(distances, 90):.1f}")
    for threshold in (5, 10, 20, 50):
        print(f"  within {threshold:>2} px: {(distances <= threshold).mean():.1%}")

    worst = sorted(results, key=lambda r: r["distance_px"], reverse=True)
    print(f"\nWorst {NUM_WORST} misses (distance px, found x,y, marked x,y, image):")
    for r in worst[:NUM_WORST]:
        print(f"  {r['distance_px']:6.1f}  ({r['found_x']},{r['found_y']})  "
            f"({r['marked_x']},{r['marked_y']})  {r['image']}")

    show_worst(worst[:NUM_SHOWN])


def show_worst(misses):
    """Top row: raw image with the found eye (red square). Bottom row: marked image."""
    fig, axes = plt.subplots(2, len(misses), figsize=(4 * len(misses), 8))
    r = settings.RED_DOT_RADIUS
    for i, miss in enumerate(misses):
        grey = plt.imread(os.path.join(RAW_DIR, miss["image"]))
        found = np.stack([grey] * 3, axis=-1)
        y, x = miss["found_y"], miss["found_x"]
        found[max(0, y - r):y + r + 1, max(0, x - r):x + r + 1] = [1, 0, 0]
        axes[0, i].imshow(found)
        axes[0, i].set_title(f"{miss['image'][:-4]}\nfound, {miss['distance_px']:.0f} px off", fontsize=8)
        axes[1, i].imshow(plt.imread(os.path.join(MARKED_DIR, miss["image"])))
        axes[1, i].set_title("marked", fontsize=8)
    for axis in axes.flat:
        axis.axis("off")
    fig.tight_layout()
    plt.show()


if __name__ == "__main__":
    main()
