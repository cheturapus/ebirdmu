# eBird Media Uploader

Match photos to your eBird checklists using capture time and GPS, review uncertain matches, and upload the approved photos to Habitat/Soundscape or Experience. You can add a caption to each photo before uploading.

The app runs on your computer and uses an internet connection to read your eBird checklists and upload photos. It accepts JPEG and HEIC photos with a capture timestamp in their metadata.

## First-time setup on macOS

1. Install Python 3.12 or newer and Google Chrome. Get an API key using your own eBird account. [Python downloads](https://www.python.org/downloads/) · [Chrome download](https://www.google.com/chrome/) · [eBird API key](https://ebird.org/api/keygen)
2. On the GitHub project page, select **Code → Download ZIP**. Unzip the download.
3. Open Terminal. Type `cd` followed by a space, drag the unzipped folder into the Terminal window, and press Return.
4. Run these commands one at a time.

   ```sh
   python3 -m venv .venv
   source .venv/bin/activate
   python -m pip install -r requirements.txt
   python app.py
   ```

The app opens in your browser. Leave Terminal open while you use it.

## Use the app

1. Choose the folder that contains your photos. Paste your eBird API key and select **Start**.
2. On your first run, sign in to eBird in the Chrome window the app opens, then select **Continue** in the app. The app remembers your key and sign-in on this computer.
3. Review flagged photos and select the correct checklist. You can also review automatic matches, remove photos from the upload, choose **Experience**, or enter a caption of up to 300 characters.
4. Select **Finish and see summary**, check the list, then select **Confirm and upload**. Leave Chrome open until the app shows **Finished**.

To open the app again, return to its folder in Terminal and run `source .venv/bin/activate` followed by `python app.py`.

The app tracks past uploads and checks filenames on each target checklist to help avoid duplicates. Keep your saved API key, browser profile, photo history, and debug logs private.

## Troubleshooting

- **Chrome cannot be found.** Install Google Chrome and restart the app.
- **Chrome says its profile is in use.** Close the Chrome window opened by the app, quit any earlier instance, and try again.
- **A photo or caption reports a problem.** Open the checklist link in the results and check the item on eBird. The app writes details to `upload_debug.log` in its own folder.

The folder picker uses macOS. On Windows or Linux, the interface has a field for typing a folder path. Those platforms have yet to be tested.
