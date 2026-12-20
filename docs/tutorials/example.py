# Copyright (c) 2026 liblaf
"""Average the columns of data/points.csv and save the result in data/centroid.csv."""

import polars as pl

from liblaf import cherries


def main() -> None:
    points = pl.read_csv(cherries.input("points.csv"))
    points.mean().write_csv(cherries.output("centroid.csv"))


if __name__ == "__main__":
    cherries.run(main)
