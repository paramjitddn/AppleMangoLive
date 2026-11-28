import pandas as pd


def main() -> None:
    path = r".\slice_explorer_positions_MAE_MFE.csv"
    df = pd.read_csv(path, nrows=5)

    need = [
        "price_t15", "price_t30", "price_t45", "price_t60", "price_t75",
        "mae_to_t15", "mae_to_t30", "mae_to_t45", "mae_to_t60", "mae_to_t75",
        "mfe_to_t15", "mfe_to_t30", "mfe_to_t45", "mfe_to_t60", "mfe_to_t75",
    ]

    missing = [column for column in need if column not in df.columns]
    present = [column for column in need if column in df.columns]

    print("present:", len(present), present)
    print("missing:", len(missing), missing)
    print("total columns:", len(df.columns))


if __name__ == "__main__":
    main()