import React, { useEffect } from "react";
import { HuntViewMain } from "./HuntViewMain";

const sendTokenToChromeExtension = ({
  extensionId,
  huntId,
}: {
  extensionId: string;
  huntId: string;
}) => {
  // @ts-expect-error
  if (
    typeof chrome !== "undefined" &&
    chrome?.runtime &&
    typeof chrome.runtime.sendMessage === "function"
  ) {
    // @ts-expect-error
    chrome.runtime.sendMessage(
      extensionId,
      { huntId },
      (response?: { success?: boolean }) => {
        // @ts-expect-error
        if (chrome.runtime.lastError) {
          return;
        }
        if (!response?.success) {
          console.log("Error sending message: ", response);
        }
      }
    );
  }
};

const App = () => {
  useEffect(() => {
    sendTokenToChromeExtension({
      extensionId: "fhldkjfidcbfienegpehemncionolmfa",
      huntId: CURRENT_HUNT_ID.toString(),
    });
  }, []);

  return <HuntViewMain huntId={CURRENT_HUNT_ID} />;
};

export default App;
