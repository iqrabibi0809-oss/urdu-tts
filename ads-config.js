// Ad slots configuration.
// Ads are INACTIVE until Stacia gets ad-network approval (e.g. Google
// AdSense). To activate later, Luna will:
//   1. set "enabled" to true
//   2. fill in the publisher / slot IDs she is given
//   3. add the network's script tag where its dashboard instructs
// Do NOT paste any ID here before approval - empty slots stay hidden.
window.ADS_CONFIG = {
  enabled: false,
  publisherId: "",   // e.g. AdSense publisher ID - added after approval
  slots: {
    top: "",         // ad slot ID for the top banner position
    middle: "",      // ad slot ID for the middle position
    bottom: ""       // ad slot ID for the bottom position
  }
};
