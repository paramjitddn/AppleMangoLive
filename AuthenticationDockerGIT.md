Authenticate Git temporarily

Run this exactly:

read -rsp "Paste token, then press Enter: " PANTHER_GITHUB_TOKEN

At the displayed prompt, paste the complete github_pat_... token and press Enter.


Enable the temporary credential cache:

git config --global credential.helper 'cache --timeout=900'


Load the token into the cache:

printf 'protocol=https\nhost=github.com\nusername=paramjitddn\npassword=%s\n\n' "$PANTHER_GITHUB_TOKEN" | git credential approve


5. Pull and rebuild

cd ~/pantherCloud

git pull origin main

Expected result should mention the updated requirements.lock.txt.
Clear the token:

unset PANTHER_GITHUB_TOKEN

git credential-cache exit

Enter the Docker project:

cd ~/pantherCloud/myQuant

Build the corrected image:

docker build -t panther-bot:latest .

Only after the build finishes successfully, remove the stopped container:

docker stop panther-bot

docker rm panther-bot

This removes only the old container. It does not remove panther-data.