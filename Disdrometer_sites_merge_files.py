#!/usr/bin/env python3

import argparse
import glob
import os
from datetime import timedelta

import numpy as np
import pandas as pd
import xarray as xr


RAIN_VARIABLE = "rain_intensity"


def get_valid_days(ds, var):
    """Return dates on which `var` has at least one finite value."""
    if var not in ds:
        raise KeyError(f"Variable {var!r} not found in dataset")

    data = ds[var]

    if "time" not in data.dims:
        raise ValueError(f"Variable {var!r} has no 'time' dimension")

    # Put time first, then check whether any value over the other dimensions
    # is finite for each timestep.
    values = data.transpose("time", ...).values

    if values.ndim > 1:
        daily_valid = np.isfinite(values).any(
            axis=tuple(range(1, values.ndim))
        )
    else:
        daily_valid = np.isfinite(values)

    days = pd.to_datetime(ds["time"].values).normalize()
    return set(days[daily_valid])


def mask_to_common_days(ds, common_days):
    """Keep only timesteps whose date is in common_days."""
    common_days = pd.DatetimeIndex(common_days).normalize()
    mask = ds["time"].dt.floor("D").isin(common_days)
    return ds.where(mask, drop=True)


def open_files(path_pattern, year, month):
    """
    Open files matching a glob pattern.

    The path may contain {year} and {month} placeholders.
    """
    pattern = path_pattern.format(year=year, month=month)
    files = sorted(glob.glob(pattern))

    if not files:
        raise FileNotFoundError(f"No files matched: {pattern}")

    return xr.open_mfdataset(files, combine="by_coords")


def at_height(data, height):
    """
    Select the nearest height, unless height is 'surface'.

    For 'surface', return the variable without selecting a height coordinate.
    """
    if isinstance(height, str) and height.strip().lower() == "surface":
        return data

    try:
        height_value = float(height)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            "height must be 'surface' or a numeric height, such as 100"
        ) from exc

    if "height" not in data.dims and "height" not in data.coords:
        raise ValueError(
            f"Cannot select height {height_value}: variable has no 'height' "
            "dimension or coordinate"
        )

    return data.sel(height=height_value, method="nearest")


def process_month(
    year,
    month,
    wind_path,
    rain1_path,
    rain2_path,
    wind_direction_var,
    wind_speed_var,
    vertical_wind_speed_var,
    height,
    output_dir,
):
    """
    Merge wind and rain data for a month and save one NetCDF file per day.

    All input paths may be glob patterns containing {year} and {month}.
    `height` must be "surface" or a numeric height.
    """
    year = str(year)
    month = str(month).zfill(2)

    datasets = {
        "winds": open_files(wind_path, year, month),
        "rain1": open_files(rain1_path, year, month),
        "rain2": open_files(rain2_path, year, month),
    }

    try:
        for name, ds in datasets.items():
            print(f"Loaded {name}: {len(ds.time)} time steps")

        # Keep only days with valid data in all three datasets.
        wind_days = get_valid_days(datasets["winds"], wind_direction_var)
        rain1_days = get_valid_days(datasets["rain1"], RAIN_VARIABLE)
        rain2_days = get_valid_days(datasets["rain2"], RAIN_VARIABLE)
        common_days = wind_days & rain1_days & rain2_days

        print(f"Wind valid days:   {len(wind_days)}")
        print(f"Rain 1 valid days: {len(rain1_days)}")
        print(f"Rain 2 valid days: {len(rain2_days)}")
        print(f"Overlapping days:  {len(common_days)}")

        # Mask to common days, sort by time, and remove duplicate timestamps.
        for name in datasets:
            datasets[name] = mask_to_common_days(
                datasets[name], common_days
            )
            datasets[name] = datasets[name].sortby("time")
            datasets[name] = datasets[name].drop_duplicates(
                dim="time", keep="last"
            )

        # Use Rain 1's time coordinate as the common time coordinate.
        target_time = datasets["rain1"]["time"]
        datasets["winds"] = datasets["winds"].reindex(
            time=target_time, method="ffill"
        )
        datasets["rain2"] = datasets["rain2"].reindex(
            time=target_time, method="ffill"
        )

        wind_ds = datasets["winds"]
        rain1_ds = datasets["rain1"]
        rain2_ds = datasets["rain2"]

        wind_direction = at_height(
            wind_ds[wind_direction_var], height
        ).compute()

        # North/south winds use Rain 1; east/west winds use Rain 2.
        mask_ns = (
            (wind_direction > 315)
            | (wind_direction < 45)
            | ((wind_direction > 135) & (wind_direction < 225))
        )
        mask_ew = (
            ((wind_direction > 45) & (wind_direction < 135))
            | ((wind_direction > 225) & (wind_direction < 315))
        )

        new_ds = xr.where(
            mask_ns,
            rain1_ds,
            xr.where(mask_ew, rain2_ds, np.nan),
        )

        new_ds["rain_intensity_ns"] = rain1_ds[RAIN_VARIABLE]
        new_ds["rain_intensity_ew"] = rain2_ds[RAIN_VARIABLE]
        new_ds["wind_direction"] = wind_direction
        new_ds["wind_speed"] = at_height(
            wind_ds[wind_speed_var], height
        ).compute()

        try:
            new_ds["vertical_wind_speed"] = at_height(
                wind_ds[vertical_wind_speed_var], height
            ).compute()
        except Exception as e:
            print(f"No vertical wind speed: {e}")

        os.makedirs(output_dir, exist_ok=True)

        dates = sorted(
            set(pd.to_datetime(new_ds["time"].values).normalize())
        )

        for date in dates:
            date = pd.Timestamp(date)
            date_str = date.strftime("%Y%m%d")

            day_ds = new_ds.sel(
                time=slice(
                    date,
                    date + timedelta(days=1) - timedelta(seconds=1),
                )
            ).compute()

            output_file = os.path.join(
                output_dir, f"asit_merged_{date_str}.nc"
            )
            day_ds.to_netcdf(output_file)
            print(f"Saved {date_str}: {output_file}")

        print(f"\nTotal daily files saved: {len(dates)}")

    finally:
        for ds in datasets.values():
            ds.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()

    parser.add_argument("--year", required=True)
    parser.add_argument("--month", required=True)

    parser.add_argument(
        "--wind-path",
        required=True,
        help="Wind file glob pattern; may contain {year} and {month}",
    )
    parser.add_argument(
        "--rain1-path",
        required=True,
        help="First rain file glob pattern; may contain {year} and {month}",
    )
    parser.add_argument(
        "--rain2-path",
        required=True,
        help="Second rain file glob pattern; may contain {year} and {month}",
    )

    parser.add_argument(
        "--wind-direction-var",
        required=True,
        help="Wind direction variable name",
    )
    parser.add_argument(
        "--wind-speed-var",
        required=True,
        help="Horizontal wind speed variable name",
    )
    parser.add_argument(
        "--vertical-wind-speed-var",
        required=True,
        help="Vertical wind speed variable name",
    )

    parser.add_argument(
        "--height",
        required=True,
        help="Required: use 'surface' or pass a numeric height, such as 100",
    )
    parser.add_argument(
        "--output-dir",
        required=True,
        help="Directory in which to save the daily NetCDF files",
    )

    args = parser.parse_args()

    process_month(
        year=args.year,
        month=args.month,
        wind_path=args.wind_path,
        rain1_path=args.rain1_path,
        rain2_path=args.rain2_path,
        wind_direction_var=args.wind_direction_var,
        wind_speed_var=args.wind_speed_var,
        vertical_wind_speed_var=args.vertical_wind_speed_var,
        height=args.height,
        output_dir=args.output_dir,
    )