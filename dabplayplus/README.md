Unchanged copies of `tools/dtr100.py`, `tools/fic.py` and `tools/pad.py` from
https://github.com/jvspier/dabplayplus (commit 5fe8d12, MIT licence, see LICENSE).

`dtr100.py` is that project's reference driver for the C100 / DTR-100 USB DAB dongle family (16c0:05dc), ported from
the vendor library: system init, band III tune with the vendor's full acquisition routine (FUN_00072400), FIC and MSC
reads. `../radio.py` uses it as a library and adds only the later fixes of the project's Kotlin driver (Dtr100.kt).
Don't edit these files; update them by copying again.

`tables.json` holds the chip's register and PLL tables that `dtr100.py` loads. That project keeps the raw extract out
of git; this copy is rebuilt from its public, generated `android/driver-dtr100/.../Dtr100Tables.kt` (same values, same
keys: rf_init_dab_pairs, rf_init_dab_tail, rf_band3_pairs, clock_plans, band3_pll, band3_plan).
