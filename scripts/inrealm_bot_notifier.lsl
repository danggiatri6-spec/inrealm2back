// =========================================================================
// InRealm 24/7 SL IM Notifier Prim (LSL)
// Rez a 1-LI prim on your SL parcel, drop this script inside, and set
// BOT_API_KEY to your Render INREALM_BOT_API_KEY (or INREALM_OWNER_API_KEY).
// Polls every 30s and sends llInstantMessage() to affected users (works even
// when users are offline!).
// =========================================================================

string API_BASE = "https://inrealm2-api.onrender.com";
string BOT_API_KEY = "PUT_YOUR_INREALM_BOT_OR_OWNER_API_KEY_HERE";
float POLL_SECONDS = 30.0;

key gPollReq = NULL_KEY;
list gAckReqs = [];

pollPending()
{
    gPollReq = llHTTPRequest(
        API_BASE + "/api/v1/inrealm/bot/pending-notifications?limit=10",
        [
            HTTP_METHOD, "GET",
            HTTP_CUSTOM_HEADER, "X-InRealm-Bot-Key", BOT_API_KEY,
            HTTP_BODY_MAXLENGTH, 16384
        ],
        ""
    );
}

ackNotification(string notifId)
{
    key req = llHTTPRequest(
        API_BASE + "/api/v1/inrealm/bot/notifications/" + llEscapeURL(notifId) + "/ack",
        [
            HTTP_METHOD, "POST",
            HTTP_CUSTOM_HEADER, "X-InRealm-Bot-Key", BOT_API_KEY
        ],
        ""
    );
    gAckReqs += [req];
}

default
{
    state_entry()
    {
        llSetText("InRealm IM Notifier (Online)", <0.2, 0.9, 0.6>, 0.8);
        llSetTimerEvent(POLL_SECONDS);
        pollPending();
    }

    on_rez(integer start_param)
    {
        llResetScript();
    }

    timer()
    {
        pollPending();
    }

    http_response(key req_id, integer status, list metadata, string body)
    {
        if (req_id == gPollReq)
        {
            gPollReq = NULL_KEY;
            if (status != 200) return;

            string arr = llJsonGetValue(body, ["notifications"]);
            if (arr == JSON_INVALID || arr == "[]") return;

            integer i = 0;
            while (i < 10)
            {
                string item = llJsonGetValue(arr, [i]);
                if (item == JSON_INVALID) jump done;

                string nid = llJsonGetValue(item, ["id"]);
                string avUuid = llJsonGetValue(item, ["avatar_uuid"]);
                string msg = llJsonGetValue(item, ["message"]);

                if (avUuid != "" && avUuid != JSON_INVALID && msg != "" && msg != JSON_INVALID)
                {
                    llInstantMessage((key)avUuid, msg);
                }
                if (nid != "" && nid != JSON_INVALID)
                {
                    ackNotification(nid);
                }
                ++i;
            }
            @done;
        }
        else
        {
            integer idx = llListFindList(gAckReqs, [req_id]);
            if (idx != -1)
            {
                gAckReqs = llDeleteSubList(gAckReqs, idx, idx);
            }
        }
    }
}
