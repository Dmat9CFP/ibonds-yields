# ibonds-yields

Public BlackRock iShares iBonds yield data for the Retirement Income Ladder Builder (`ladder.html`). This repository holds that yield file and the script that updates it. It does not hold client data.

## How yield refresh works

`refresh.py` downloads the public BlackRock iBonds ladder feed (one GET, no login) and writes `data/yields.json`. It replaces that file only when the result has fund lists, known tickers, yields in a sane range, and an `asOf` date that parses. A bad iBonds fetch leaves the last good file in place.

The same run reads 7-day SEC yields for three money market funds. PJTXX (JPMorgan U.S. Treasury Plus Money Market Fund, Premier) and VHPXX (JPMorgan 100% U.S. Treasury Securities Money Market Fund, Premier) come from J.P. Morgan's public product data. CAIXX (Federated Hermes California Municipal Cash Trust, Wealth shares) comes from Federated Hermes' public daily performance data; Federated labels that figure the 7-day net yield. If one of those fetches fails, that fund keeps its last yield and as-of date; the iBonds data still updates. `vhpxx` and `caixx` are omitted only when there has never been a good value for that fund. Existing `tips`, `corporate`, `treasury`, `muni`, and `pjtxx` keys are unchanged.

A GitHub Actions workflow runs the script on weekdays after the US market close, and commits `data/yields.json` only when it changed.

`ladder.html` is the ladder tool. Open that file in a browser. It does not refresh by itself. **Refresh yields** downloads `data/yields.json` from this repository. If that fails, or you are offline, import a BlackRock file from the Yields & data panel. Nothing you type in the tool is uploaded.

## Run a refresh manually

On GitHub: **Actions** → **Refresh iBonds yields** → **Run workflow**.
