# Hosting the connector on Google Cloud Run for free

This guide puts the connector online so everyone at FED can use it in claude.ai. It takes
about 20 minutes and needs no software on your computer: everything runs in your browser.

A script does the setup. It keeps the connector inside Google's free allowance and adds
safeguards so it can't quietly run up a bill (see [What keeps it free](#what-keeps-it-free)).

## What you need

1. A Google account. Use one FED can keep long term, since it will own the project and the bill.
2. A debit or credit card. Google asks for one to verify the account, even for free use.
3. Nothing to install. In Part B you download the code from
   [github.com/yuvrajkhetan/indiacode-mcp](https://github.com/yuvrajkhetan/indiacode-mcp), which is public.

## Part A. Set up Google Cloud (once)

1. Go to [console.cloud.google.com](https://console.cloud.google.com) and sign in.
2. Accept the terms. If Google offers the **Free Trial** ($300 of credit for 90 days),
   take it and enter the card. Google does not charge anything during the trial.
   - Choose India as the country if FED is billed in India, so the account bills in rupees.
   - **Important:** when the trial ends, Google closes the trial account and stops the
     connector unless you upgrade. Around day 80, go to **Billing** and click
     **Upgrade** (or **Activate full account**). The safeguards below keep it free after that.
3. Create a project just for the connector:
   - Click the project picker at the top of the page, then **New project**.
   - Name it `india-code-mcp`. Google shows a **Project ID** under the name (often the same,
     sometimes with numbers added). Write the Project ID down.
   - Click **Create**.
   - Don't put anything else in this project. The kill switch turns off the whole project
     if it ever starts to cost money.
4. Check the project is linked to billing: open the menu (☰), choose **Billing**, and select
   the project. If it says the project has no billing account, click **Link a billing account**.

## Part B. Deploy the connector

5. Click the **Activate Cloud Shell** button (a `>_` icon) at the top right of the console.
   A terminal opens at the bottom of the page. Cloud Shell is free.
6. Copy each command below into Cloud Shell and press Enter. If Cloud Shell asks to
   **Authorize**, click it.

   Download the connector:

   ```bash
   git clone https://github.com/yuvrajkhetan/indiacode-mcp.git
   ```

   Go into its folder:

   ```bash
   cd indiacode-mcp
   ```

   Choose your project (use the Project ID from step 3):

   ```bash
   gcloud config set project YOUR_PROJECT_ID
   ```

   Run the setup:

   ```bash
   bash deploy/cloud-run.sh
   ```

7. Wait 5 to 10 minutes. The script works through 9 numbered steps and checks that
   everything works at the end. It finishes by printing an address like:

   ```
   https://indiacode-mcp-abc123-uc.a.run.app/mcp-Xy7...
   ```

   **Keep this address private.** Anyone who has it can use the connector, and their use
   counts against FED's free allowance. Share it only through claude.ai (Part C), not by email.

## Part C. Add it to claude.ai

8. **For everyone at FED** (needs an Owner of FED's claude.ai organisation): go to the
   organisation settings, open **Connectors**, choose **Add custom connector**, name it
   `India Code`, and paste the address. Members can then turn it on from their own
   connector settings.
9. **Just for you:** go to **Settings > Connectors > Add custom connector**, name it
   `India Code`, and paste the address.
10. Test it: in a new chat, ask *"What does section 10 of the Indian Contract Act say?"*

## What keeps it free

Google's free allowance each month covers 2 million requests, 180,000 vCPU-seconds and
360,000 GiB-seconds of Cloud Run. Billing only runs while the connector is answering, so
that is roughly 50 hours of answering a month. A typical question takes 2 to 15 seconds,
which comes to many thousands of questions a month.

| Safeguard | What it does |
|---|---|
| At most 1 instance | Cloud Run can't add copies of the server when busy, so the cost can't climb fast. |
| No idle instances, CPU only during requests | Nothing is billed when nobody is asking anything. |
| 1 vCPU with 2 GiB | Both allowances run out at the same rate, so the extra memory is free. It leaves room for OCR. |
| OCR one page at a time, at most 30 pages or 30 seconds per request, PDFs up to 80 MB | Keeps memory use and request times down. A long scan is finished over a few requests, since pages already read are kept. |
| Secret address | Only people with the full address can use the connector. The usual `/mcp` address returns "not found". |
| Region `us-central1` | Google's free storage allowance only applies in US regions, and its free data-transfer allowance is for traffic leaving North America. |
| Old images deleted | Only the 2 newest container images are kept, inside the free 0.5 GB. Build uploads are deleted after a day. |
| Build logs in Cloud Logging | Free up to 50 GiB a month; nothing is stored in paid buckets. |
| Budget with email alerts | A budget of 1 (₹1 or $1) a month on this project only. Google emails the billing administrators at 50% and 100%. |
| **Kill switch** | Google sends the budget's figures to the connector several times a day. If the month's cost reaches the limit, the connector switches billing off for the project. That stops everything in it, so nothing more can be charged. |

**Limits of the safeguards.** Google's cost figures can lag by several hours, and Google says
charges can take up to two days to appear. So in a worst case, such as someone hammering the
connector with requests, a small amount could be charged before the kill switch acts. The
1-instance limit keeps that amount small. The free allowance is per billing account: if FED
runs other Cloud Run services on the same billing account, they share it.

To use a different limit, for example ₹100:

```bash
KILL_AT=100 bash deploy/cloud-run.sh
```

## Everyday tasks

**Update the connector** after changes are pushed to GitHub. In Cloud Shell:

```bash
cd ~/indiacode-mcp && git pull && bash deploy/cloud-run.sh
```

The address stays the same.

**Check costs:** ☰ > **Billing** > **Reports**, filtered to the project. It should show ₹0.

**See what the connector is doing:** ☰ > **Cloud Run** > `indiacode-mcp` > **Logs**.

**If the address leaks**, give the connector a new one, then update it in claude.ai:

```bash
cd ~/indiacode-mcp && NEW_ADDRESS=1 bash deploy/cloud-run.sh
```

**If the kill switch fires**, Google emails you and the connector stops.

1. Look at ☰ > **Billing** > **Reports** to see what cost money.
2. To turn it back on, go to ☰ > **Billing** > **Account management**, find the project
   and link it to the billing account again.
3. Then run the update command above. Google warns that some resources may have been
   removed, and the script recreates them.

**Remove everything:** ☰ > **IAM & Admin** > **Settings** > **Shut down**. Billing stops
at once and Google deletes the project after 30 days. Also delete the budget under
☰ > **Billing** > **Budgets & alerts**.

## If something goes wrong

- **"no billing account linked"**: do step 4, then run the script again.
- **"Propagation of the new permission may take a few minutes"** (often with
  `PERMISSION_DENIED` and `serviceusage`): Google is still switching services on for a new
  project. The script waits and tries again for up to 5 minutes by itself. If it still
  stops, wait 10 minutes and run it again.
- **Other permission errors**: you need to be an Owner of the project and a Billing Account
  Administrator. Whoever created the account and project has both.
- **"allow-unauthenticated" or "domain restricted sharing" errors**: your Google account
  belongs to an organisation (for example a Google Workspace domain) whose policy blocks
  public services. Ask its admin to allow it for this project, or use a project outside
  that organisation.
- **"could not read from indiacode.gov.in"**: India Code may be down. Try again later. If
  it keeps failing, India Code may be blocking Google's US servers. You can run in Mumbai
  instead with `REGION=asia-south1 bash deploy/cloud-run.sh`. Google's free storage
  allowance doesn't apply there, so expect a few paise a month for build storage.
- **Build failed**: the script prints a link to the build log. Running it again usually
  fixes a one-off failure.
