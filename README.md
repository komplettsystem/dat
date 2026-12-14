# data-transformer

You send a file in whatever shape your systems export it. You get the same data back in the layout a channel expects: a Google Merchant or Meta product catalog, a GA4 or Meta event list, a list of leads, or a layout you describe yourself. You don't write the conversion, you don't keep it up to date, and you need no technical knowledge to use it.

## The problem it solves

Every channel that takes your data wants it in its own layout, and your shop, CRM or analytics tool exports something else. Prices come as `1.249,00`, colours in German, sizes and variants on separate rows, the category in your own words. Usually someone writes a conversion by hand and fixes it every time a column moves. This service works out the conversion the first time it sees your file, checks it, and then keeps it as fixed rules. Later files with the same columns go through those rules directly, in seconds, without any further cost for the model.

**Live:** https://app.rules.work (an invitation is needed to use it).

> **Status:** what runs today is a working demo, not a service built for operations at scale. It runs as a single process on a small server shared with other apps, takes one run at a time, and the free plan allows small files only (5 MB, 20,000 rows). It is there to try the idea on your own files, not to carry a business's daily feeds.

## How you use it

1. **You get an invitation link.** Opening it shows what is sent to a language model and how personal data is hidden. You tick a box and get your access token, once. There are no usernames or passwords.
2. **You upload a file** on the upload page: csv, Excel, json, jsonl or parquet. No file at hand? The page offers a made-up product catalog of 10,000 variants to try.
3. **You make a job:** which file it reads and which layout you want back. If your data is split over two files, such as products and stock, a job can merge them.
4. **You check the mapping the first time.** Before anything is written, the page shows for every field of the layout which of your columns fills it and what is done to the value, how much of a sample comes out filled and valid, any problems, and the first 10 rows of the result. If a field comes from the wrong column, you pick the right one. If it looks right, you press Run.
5. **You download the result**, as csv by default or as Excel, jsonl or parquet. Next to it is a short report: rows in and out, and for each field how many rows were filled, left empty or rejected.
6. **Next time, it just runs.** A later file with the same columns uses the approved mapping straight away and makes no model call.

You can do the same from a script (a Google Sheets script that sends a sheet is included; it has not yet been run inside Google itself) or from an assistant such as Claude Code, Cursor or VS Code, which connect to the service as an MCP server with your token. The Claude.ai, Claude Desktop and mobile app connectors do not work with it, because they need a sign-in this service does not have.

## What it does for you

1. **Converts values, not only columns.** German number formats become prices with a currency, `neu` becomes `new`, `schwarz` becomes `black`, dates and times become the format the channel wants, and personal identifiers can be hashed the way Meta asks.
2. **Finds what is only written in the text.** If the colour column is empty but the title says "Jacke in schwarz", it fills in the colour. It sorts your own category labels into Google's product taxonomy of 5,595 categories. A value you provided is never replaced quietly: when the text says something different, your value stays and the finding is noted in an extra `_extension` column of that row.
3. **Checks its own work.** Required fields filled, allowed values only, valid prices, links and dates, and whether each field holds the kind of value it should (a colour in a price field is caught). If it cannot reach the bar, it says which fields fail and why, instead of handing you a doubtful file.
4. **Notices when your data changes.** If a column the mapping needs is renamed or gone, nothing is run and nothing is charged: you see which columns are missing, a suggestion for the new name, and a "Match again" button. New columns never stop a run. If the values move (prices ten times higher, a field suddenly mostly empty), you are told, and you can confirm with "The new values are right".
5. **Takes feedback.** You can report a field that looks wrong. The next run of that job checks the mapping again with your note in view.

## Layouts it knows

Google Merchant products, Meta product catalogs, GA4 and Meta events, Google Ads remarketing events, lead generation, and the Google and Meta feeds for hotels, flights, destinations, vehicles, real estate, jobs, education and local listings: 22 in all, taken from the published specifications.

If none fits, you bring your own. The easiest way is to upload an example file with the column names you want: the page lists them with a guessed type each, you correct what is wrong, and save.

## Your data

1. Your uploads and results are deleted after about a day. Download a result when the run finishes.
2. The model sees column names and a sample of rows, only the first time a file structure is seen. Before that, email addresses, IBANs, international phone numbers and columns named like personal data are replaced by their shape (`Xxxx.Xxx@xxxx.xxx`). A column of names called just `name` is not recognised; it can be added to your rules.
3. Your account sees only its own files, jobs and results.
4. Your plan sets the limits: file size, rows, runs per day and how much the model may cost per month. Working out a new file structure has cost under two cents in our test runs, and a run on a known structure costs nothing.

## How far it is

It works end to end on made-up product, event and lead files with errors planted in them, mapped with a small, cheap model. It has not yet been measured on real customer files. Known gaps for a user:

1. Text is searched with word lists and patterns, so "red" is found in "in red", but a paraphrase is missed.
2. Sorting into a category needs a column with your own category labels (up to 300 different ones); a file with titles only gets no category.
3. Google Sheets, OneDrive or SharePoint files are not read directly yet: save or download them as `.xlsx` and upload that.
4. Runs on a schedule need a data source that stays, such as your own cloud storage, because uploads are deleted after a day.

## Documentation

1. `docs/CUSTOMER-GUIDE.md`: the step-by-step guide for people who use the service, with the upload page, scripts and tokens.
2. `docs/REFERENCE.md`: how the engine works inside, the HTTP API and MCP tools, configuration, schemas, measured runs and all known limits. Start here if you run or change the service.
3. To try the page on your own computer: `bash examples/try_the_page.sh` (needs the setup below and a model key). It makes a demo account and a sample file, prints an invitation link and starts the service at `http://127.0.0.1:8765`.

## Setup and tests

Python 3.11 or newer (the GitHub test run uses 3.14).

```
python3 -m venv .venv
.venv/bin/pip install -e '.[parquet,zstd,mcp,excel]'  # add s3, gcs or azure for cloud storage
cp .env.example .env                              # then put your OpenRouter key in .env
.venv/bin/python -I -m unittest discover -s . -t .
```

558 tests, offline, with a stand-in for the model: they need no API key and no network.
