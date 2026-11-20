const preferenceForm = document.querySelector("[data-profile-map-preference]");
const providerSelect = preferenceForm.elements.provider;
const savePreference = preferenceForm.querySelector("button");
const preferenceFeedback = document.getElementById("profile-map-feedback");
let savedProvider = providerSelect.value;

preferenceForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const values = new URLSearchParams(new FormData(preferenceForm));
  providerSelect.disabled = true;
  savePreference.disabled = true;
  preferenceFeedback.className = "small mt-2 mb-0";
  preferenceFeedback.textContent = "正在保存…";
  try {
    const response = await fetch(preferenceForm.action, { method: "POST", body: values });
    if (!response.ok) throw new Error("Preference request failed");
    const result = await response.json();
    if (result.ok !== true || result.provider !== values.get("provider")) {
      throw new Error("Preference was not confirmed");
    }
    savedProvider = result.provider;
    preferenceFeedback.textContent = "地图偏好已保存。";
  } catch {
    providerSelect.value = savedProvider;
    preferenceFeedback.classList.add("text-danger");
    preferenceFeedback.textContent = "地图偏好保存失败，已恢复上次保存的选择。请重试。";
  } finally {
    providerSelect.disabled = false;
    savePreference.disabled = false;
  }
});
