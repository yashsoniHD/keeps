# Keeps for Claude

Ask Claude about anything you saved in Keeps: "what was that mango recipe I saved?", "which
places did I save in Goa?", "summarise what I saved last week". Claude searches your live
library, reads the matching notes and links back to them.

## Install

**Claude app or claude.ai**

1. Open **Customize > Plugins**, choose **Add > Add marketplace**, and enter
   `https://github.com/yashsoniHD/keeps`.
2. Install **Keeps**, open its **Connectors** tab and connect **keeps**.
3. Sign in with the Google account you use for Keeps and press **Allow**.

On a Claude Team or Enterprise plan, an Owner first has to add the connector for the
organization. Each member still signs in to their own Keeps account.

**Claude Code**

```
/plugin marketplace add yashsoniHD/keeps
/plugin install keeps@keeps
/mcp
```

In `/mcp`, choose **keeps** and authenticate.

## Data

The plugin talks only to the Keeps API. Claude can search and read the notes of the account you
sign in with. It cannot see anyone else's, and it cannot add, change or delete notes. Notes it
reads become part of your Claude conversation. To cut access, open Keeps > Settings > Connected
apps and press **Disconnect**.
