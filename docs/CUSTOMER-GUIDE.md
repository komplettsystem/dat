# Sending your data: a guide for customers

Send a file in the layout your system exports (a product catalog, events, leads) and get it back in the layout a channel needs, for example Google Merchant or a Meta product catalog. A model works out the mapping for the first file with a new layout; later files with the same columns run on fixed rules, with no model cost. The quickest way to start is the upload page ([Way 0](#way-0-the-upload-page-the-easiest)).

This guide is for people who use the service, not for people who run it. You do not need a username or a password: you identify yourself with a token, a long secret code that we give you once. When the guide says "we", it means the people who run the service.

## What we give you

1. The **service address**. In the commands below it is written `<service address>`: replace it with ours.
2. An **invitation link**. Opening it first shows what the service sends to a language model and how personal data is hidden; tick the box to agree and press the button, and your **token** appears once. Copy it into a password manager before you leave the page. The link works once and stops working after a few days, so use it soon. If it has stopped working, ask us for a new one.
3. Your **job**. A job is the standing instruction "read this file, turn it into that target format, keep the result". You can make one yourself on the upload page: open "Make a new job", choose the result you want (for example Google Merchant product or Meta product catalog), name the job and give the name of the file it reads. A job you make is called `<your account>--<name>`. The free plan allows 3 jobs of your own. We can also set one up for you. If none of the listed results fits, open "Use a result format of my own". The easiest way is to start from an example: choose a csv or Excel file that has the column names you want in the first row (or a json or jsonl file with one example record), and the page lists the columns with a type it guessed for each. Change a name or a type, tick which fields are required and which hold personal data, and save. You can also write the format yourself as a small JSON file (the page shows an example). Your own format is listed under Yours, only you can see it, and the free plan allows 1.
4. The **file name** your job reads, for example `leads.jsonl` or `catalog.xlsx`. A run reads that file unless you choose another upload for it: on the page, step 2 offers every file you sent, and over the API a run takes `"files": {"catalog": "catalog-2026-12-02.csv"}` naming the upload for each feed, so dated names work and nothing is overwritten. Use letters, digits and the characters `_ . -` only: a name with spaces is refused.
5. If you use Google Sheets: the file `google_sheets_push.gs`, which is the script for Way 1.

## Words used

1. **Token:** the secret code that says who you are. Whoever holds it can act as you, within what it allows.
2. **Customer token:** allows everything for your account: send files, start runs, download results, report problems, make more tokens.
3. **Push token:** allows only sending a file, starting a run, and checking how a run is going or how much of your allowance is left. Use it wherever the token has to sit inside something others can open, such as a spreadsheet script.
4. **Run:** one pass of the job over your file. It takes seconds to minutes.
5. **Terminal:** the window where you type commands. On a Mac, press Command and Space, type Terminal and press Enter. On Windows, open the Start menu and type PowerShell. Type `cd Downloads` and press Enter to move to the folder with your file, or use the name of the folder where it is.
6. **curl:** a command that is already installed on Mac and Linux and sends a request to the service. On Windows we give the PowerShell form instead.
7. **csv, Excel and parquet:** your results come as csv files by default, which open in Excel, Numbers and Google Sheets. You can ask for an Excel file for any run. Parquet is a compact data file for data teams that Excel cannot open; use it only if you know you need it.

## What happens to your file

1. The first file with a new layout is read by a model, which works out which of your columns feeds which field of the target format. Later files with the same columns run without a model and do not use your monthly allowance for new layouts.
2. The result is a csv file unless you ask for another format. You choose the format for each run: csv, Excel, jsonl or parquet. On the upload page it is a menu, and the page remembers your last choice in your browser. We can also set a default for your account. Your upload and the result are deleted after about a day. The upload page, and the lists of your uploads and outputs (the commands in "Getting your result"), show when each one goes. Download the result when the run finishes.
3. Before the model sees anything, email addresses, IBANs, international phone numbers and columns named like personal data (email, phone, first name, address and the like) are replaced by their shape, for example `Xxxx.Xxx@xxxx.xxx`. A column that holds people's names but is called just `name` is not recognised: tell us and we add it to your rules.
4. Your plan sets limits: file size, rows, runs per day and how much the model may cost you per month (a new layout costs a cent or two; the page shows what is left). The free plan has no schedule. Ask us for a plan that has one. A schedule also needs a data source that stays, such as your own cloud storage: a job that reads a file you upload cannot be scheduled, because uploads are deleted after about a day.

## Your tokens

1. For anything that lives inside a document, make a push token. Someone who copies it from a spreadsheet script can send files to your account and can use up your runs for the day and your allowance for the month, and a new upload with the same name replaces yours. They cannot download your results or read anything else.
2. The easiest way to get a push token is to ask us. You can also make one yourself with your customer token, in a terminal on a Mac or Linux (on Windows, ask us):

```
read -s TOKEN
SERVICE="<service address>"
curl -X POST "$SERVICE/tokens" -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" -d '{"scope": "push", "label": "sales sheet script"}'
```

   Paste your customer token after the first line and press Enter: nothing is shown on the screen. The answer contains the new token. It appears only once, so copy it now.
3. To see your tokens, and when each was last used, send `GET /tokens` with `curl "$SERVICE/tokens" -H "Authorization: Bearer $TOKEN"`. The list shows an id for each token and never the secret itself. To cancel one, use `curl -X DELETE "$SERVICE/tokens/ID" -H "Authorization: Bearer $TOKEN"`, with the id from the list.
4. If a token may have leaked, replace it. On the upload page press "Replace this token with a new one": the new token appears once and the old one stops working at once. A token you put in a script can be replaced by asking us, or in a terminal: `curl -X POST "$SERVICE/tokens/ID/rotate" -H "Authorization: Bearer $TOKEN"`, with the id from the list in step 3. Then put the new token into the script. If someone else already replaced your token, tell us: we cancel all your tokens and send you a new invitation link.

## Way 0: the upload page (the easiest)

Open the service address in your browser. You see a page called "Upload a file, get the result".

1. Paste your token and press Use this token. The page remembers it only in this browser tab and forgets it when you close the tab. It shows your plan and what is left of your allowance.
2. Under 1, choose your file. Any file name works: the file is kept under its own name (spaces and odd characters are replaced), and you choose which file a run reads in step 2. If a file with that name is already there, the new one gets a number (`catalog_2.csv`) and nothing is overwritten; to replace a file, delete the old one under "Files you uploaded" first. This numbering is the page only: a script that uploads to the API under a name replaces the file of that name.
3. Press Upload. The page says "Uploaded as ..." and what to do next. No file to try? The two buttons above the file box upload the sample catalog and its changed version for you.
4. Under 2, choose your job and, if you want something other than csv, the result format. Then press Run. The page shows how the run is going and ends with a line such as "Done: locked_new, 300 rows in 12 s (10 s waiting for the model). Model: 3 calls, $0.0094. Your result is leads.csv, under Your results." (a result is named after the file it was made from, `leads.csv` gives `leads.csv` or `leads.xlsx`, so a file with a new name gives a new result and does not replace the last one; if two of your jobs read the same file, the second result gets a number, `leads_2.csv`. An Excel or Parquet result also carries the name of your file and the target format inside the file itself, a csv result does not) If a later file has the same columns but the values look different (prices ten times higher, a field that is mostly empty), the page says so after the run and, when no field fails its checks, shows a button "The new values are right". Press it if they are: later files are compared with the new values and nobody is asked again. The saved mapping keeps running meanwhile, and a new version of it is never kept if it would fill fewer fields than the saved one; the note says what it would have lost. The first time a job needs a mapping, or after you press Match again, the page does not write a file yet. It shows the mapping in plain words (for every field where it comes from, how much of a sample is filled and valid), any problems, and the first 10 rows of the result. If it looks right, press Run: that approves the mapping and makes the file. If not, choose another file or job, or press Match again. If a field comes from the wrong column, use the last column of the mapping: choose the right column (or leave the field empty if it is optional), and the mapping is made again with only that field changed, with nothing sent to the model for the rest. Under the mapping you can also fill a field that is empty from a column of your file. "Undo my change" takes it back. These changes belong to that job only. After that, runs on files of the same structure need no review and go straight through. Under the result the page shows a report of the run: which file was read (name, size, when you uploaded it), how many rows came in and went out, for every field how many rows have a value, how many are empty and how many were rejected, what was found in the text, and which fields the text search was not used for and why. The report is a file next to your result (called `<result name>.report.json` under Your results), downloaded the same way and deleted with it, so keep a copy if you want one. A run with a mapping that is already locked says "No model calls, no model cost". If you upload a file whose columns differ from the one the job was set up with and the saved mapping needs a column that is no longer there, nothing is run and nothing is charged: the page says which columns are missing, suggests a column that looks like the new name, and shows a Match again button. Press it to have the model fit the mapping to the new file; it starts from the saved mapping and uses a little of your model budget for the month. New columns that the saved mapping does not use never stop a run: it goes ahead and tells you about them. To try it, upload the changed sample (`/sample-catalog-changed.csv`), choose it in the "Run on this file" list in step 2 and run the job again.
4a. When your data is split over two files (for example products and stock), upload both, then under "Make a new job" (open by default) choose the first file under "File it reads" and the second under "Merge with". A job's files are fixed when it is made, so merging two files is a job of its own: a job that reads one file shows "Merge with a second file" under its file choice, which opens that form with the job's result and file already chosen.
4b. If you work with an agent such as Claude Code, Cursor or VS Code, it can use the service as an MCP server at `https://<this address>/mcp`, with your token as a bearer header, for example `claude mcp add --transport http dat https://<this address>/mcp --header "Authorization: Bearer <your token>"`. The agent can then see your jobs and usage, upload small files, run jobs and read the results, within your plan's limits, and nothing of anyone else's. A script's `push` token is refused there. Limitation: the Claude.ai, Claude Desktop and mobile app connectors do not work with this service, and support for them is not planned for now. Those apps only connect to a server through an OAuth sign-in, which this service does not have, and they cannot send your token as a header. Use Claude Code, Cursor or VS Code, or the upload page and the HTTP API.
5. Under 3, press Download next to your result. Results and uploads are deleted after about a day, and the page shows when.
6. To see how your file was turned into the target layout, choose your job and press "How is my file mapped?". The page lists, for each field of the target, which of your columns feeds it and what is done to it (trimmed, read as a number, translated, and so on), and says which target fields nothing feeds. Run the job once first: before that there is no mapping to show. If a field looks wrong, tell us which one (your assistant can use `flag_issue`), and we can put an earlier version back.

No file to try? Under 1 the page has a link to a sample catalog (`/sample-catalog.csv`, also readable without a token): 10,000 made-up product variants of about 1,400 parent products in a small shop's own layout, so not yet in the Google or Meta layout. Every row is one variant (one size and color) with the id of its parent product, the parent's name, brand, category and text repeated, prices written like 1.249,00, German words (neu, ja, schwarz, Herren) and a weight in grams. A few rows have no EAN or no text, on purpose, so you see how gaps are reported. Some facts are only in the text: in some rows the color or gender column is empty and the title says it ("in schwarz", "Herren"), the children's jackets say Kinder, and some descriptions name a pattern (gestreift, kariert). Where the service finds such a value it fills the empty field and notes it in the `_extension` column of that row. Upload it, make a job with the layout `google_merchant_product` or `meta_commerce_product` (the job form on the page offers both), and run it. The first run uses a model to work out the mapping and uses a little of your model budget for the month (a cent or two).

If your token is a push token (see "Your tokens"), the page shows only steps 1 and 2 and asks you to type the job name, because a push token cannot list jobs or download results.

If Send or Run is refused, the page says why in plain words, for example that a limit was reached and in how long you can try again.

## Way 1: a menu in your Google Sheet

This adds a menu to your spreadsheet that sends one tab to the service and starts the run. We have tested the script's logic outside Google, with stand-ins for Google's objects and against our own service. It has not been run inside Google yet. If it shows an error the first time, send us the message from Executions (see step 5).

1. Open your spreadsheet, choose Extensions, then Apps Script. Delete the empty function and paste the whole script.
2. On the left, open Project Settings (the gear), scroll to Script properties, and add these, one by one:
   - `SERVICE_URL`: the service address, without a slash at the end.
   - `TOKEN`: your push token.
   - `FILE_NAME`: the file name we gave you. It must end in `.jsonl`. This is a text format with one record per line, which the script writes for you.
   - `SHEET_NAME`: the tab to send, for example `Leads`.
   - `HEADER_ROW`: optional. The row that holds your column names, if it is not row 1.
   - `JOB`: the job name we gave you. Without it the file is uploaded but nothing runs.
3. Save, then reload the spreadsheet in your browser. A menu called Data transformer appears. Choose Data transformer, then Send this sheet.
4. The first time, Google asks you to allow the script. Google may show a warning that the app is not verified, because the script is yours and Google has not reviewed it. That is how Google normally treats your own scripts. You will probably need to choose Advanced and then the "Go to" link (we have not tested this screen). Allow access to the spreadsheet and to send data out.
5. To see what happened, open Executions in the left bar and open the latest entry. It shows that the file was uploaded, the run started, and how the run ended: its status and the number of rows, or the reason it failed. A refusal shows the reason, for example that a limit was reached and when you can try again.

What it sends: the cells as they are, one record per row, labelled with your column names. A blank column name becomes `column_<number>` and a repeated name gets `_2`, `_3`. Dates become text (`2026-11-01`, or `2026-11-01 10:15:00`), empty cells stay empty, and empty rows are skipped. Formulas are sent as their calculated value, and a number formatted as a percentage or as money is sent as the plain number (0.25, not 25%). One upload can be up to 50 MB, which is Google's limit, and your plan may allow less.

The script does not download the result, because that needs your customer token, which must not sit in a script. Use "Getting your result". The free plan has no schedule: if you put the script on a timer of your own, each run counts against the same daily limits.

## Way 2: a file from your computer

For an Excel workbook or a csv file on your computer. Save Excel files as `.xlsx` (the old `.xls`, `.xlsm` and `.ods` are refused). A title above the table, a cover sheet and hidden sheets are fine. If the service picks the wrong sheet or row, tell us and we name the sheet and the header row in your rules.

If you prefer the command line, or want to build it into something, here is the same thing as commands. On a Mac or Linux terminal, one line at a time. The first line asks for your token without showing it, so it does not stay in the terminal's history:

```
read -s TOKEN
SERVICE="<service address>"
curl -X PUT "$SERVICE/uploads/catalog.xlsx" -H "Authorization: Bearer $TOKEN" --data-binary @catalog.xlsx
curl -X POST "$SERVICE/jobs/YOUR_JOB/run" -H "Authorization: Bearer $TOKEN" -d '{"format": "xlsx"}'
```

The `-d` part is optional: it asks for an Excel result for this run (also `csv`, `jsonl`, `parquet`). Without it you get your account's default. The last command answers with a `run_id`, for example `{"run_id": "a1b2c3d4e5f6"}`. Ask how the run is going, and repeat after a few seconds (not more often than every 2 seconds) until the answer says `"state": "done"`:

```
curl "$SERVICE/runs/a1b2c3d4e5f6" -H "Authorization: Bearer $TOKEN"
```

When it is done, the answer holds a `download` name. That is what you fetch in "Getting your result". `"state": "failed"` comes with the reason.

On Windows PowerShell the same steps are below. We have not tested them on Windows.

```
$token = Read-Host "Token"
$service = "<service address>"
Invoke-RestMethod -Uri "$service/uploads/catalog.xlsx" -Method Put -InFile .\catalog.xlsx -Headers @{Authorization="Bearer $token"}
$run = Invoke-RestMethod -Uri "$service/jobs/YOUR_JOB/run" -Method Post -Headers @{Authorization="Bearer $token"}
Invoke-RestMethod -Uri "$service/runs/$($run.run_id)" -Headers @{Authorization="Bearer $token"}
```

## Way 3: your AI assistant

Give your assistant the address `<service address>/llms.txt`, which needs no token. That page tells it the order of calls and how to behave: check the allowance first, send one file per run, wait when it is told to wait, and stop and tell you when the plan does not allow something. An assistant that can run commands or make web requests can do everything in Way 2 for you.

Choose the token by what the assistant should do. A push token if it should only send data and start runs. A customer token if it should also download the result. Put the token in the assistant's own settings for secrets, not into the chat: whatever you type into a chat can be kept.

The service's MCP server (a connection that some assistants use) runs on our side, not as an address you can connect to. A hosted version that accepts your token is not built yet.

## Getting your result

You need your customer token for this. A push token is refused. The commands use the same `TOKEN` and `SERVICE` variables as Way 2 (set them first with the first two lines of Way 2).

1. List the results held for you: `curl "$SERVICE/outputs" -H "Authorization: Bearer $TOKEN"`. Each entry has a name and the time it will be deleted.
2. Download one: `curl "$SERVICE/outputs/NAME" -H "Authorization: Bearer $TOKEN" -o result.csv`. Use the name from the list or from the finished run, and give the file the ending that matches (`.xlsx`, `.csv`, `.parquet`). In PowerShell: `Invoke-WebRequest -Uri "$service/outputs/NAME" -Headers @{Authorization="Bearer $token"} -OutFile result.csv`.
3. Or ask us, or your assistant, to fetch it.
4. The list of your uploaded files is `curl "$SERVICE/uploads" -H "Authorization: Bearer $TOKEN"`.

## Microsoft Excel and OneDrive

There is no tested script for Excel yet. Today, save the workbook as `.xlsx` and send it with Way 2, or ask your assistant to. Reading a workbook straight from OneDrive or SharePoint is planned and not built.

## If a call is refused

1. **429 `quota_exceeded`:** a limit that resets. The answer says how many seconds to wait. Do not try again sooner.
2. **403 `not_in_plan`:** your plan does not allow it, for example a file that is too large, a schedule, or your own storage. Waiting does not help. The answer has the address where to ask for another plan.
3. **403 `token_scope`:** you used a push token for something only a customer token may do.
4. **401:** the token is wrong or has been cancelled.
   **429 `too_many_failures`:** too many wrong tokens or wrong invitation links were tried by the same program on your address in the last minute. Wait the number of seconds in the answer. A request with a right token still works.
5. **404 "not found":** the job, file or token does not exist or is not yours.
6. **A run that starts and then fails:** the run's answer carries the same kind of code and, for a limit, the wait time.
7. **A value missing from a csv result:** a csv result leaves out any text that a spreadsheet would run as a formula when someone opens the file, for example text starting with `=`. The field is empty, and the original is kept in the `_extension` column with the action `dropped_formula`. An Excel result stores such text as text, and parquet and jsonl keep it as it is.
