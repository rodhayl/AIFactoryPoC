"use strict";
// Only local metadata. Never discover models, read credentials, call an SDK or use storage.
for (const form of document.querySelectorAll("form[data-model-settings]")) {
  const providers = JSON.parse(form.dataset.providers);
  const routes = JSON.parse(form.dataset.genericRoutes);
  const field = name => form.elements.namedItem(name);
  const provider = field("provider"), model = field("model"), mode = field("mode"), endpoint = field("api_base");
  const hint = form.querySelector("[data-model-capability]");
  const picker = form.querySelector("[data-openrouter-picker]");
  const choices = form.querySelector("[data-openrouter-model]");
  choices.addEventListener("change", () => {
    if (choices.value) { model.value = choices.value; update(); }
  });
  let previous = provider.value;
  let previousFamily = model.value.split("/")[0];
  function update(changedProvider = false) {
    const spec = providers[provider.value];
    if (!spec) return;
    if (changedProvider) {
      const old = providers[previous];
      if (provider.value === "litellm" && old && old.prefix && model.value) model.value = old.prefix + model.value;
      else if (!model.value || (old && model.value === old.model) || previous === "litellm") model.value = spec.model;
      field("key_env").value = ""; // switching destination never silently reuses another provider's reference
      endpoint.value = spec.base;
    }
    const family = model.value.split("/")[0];
    if (!changedProvider && provider.value === "litellm" && family !== previousFamily) field("key_env").value = "";
    const route = provider.value === "litellm" ? routes[family] : null;
    const modes = provider.value === "litellm" ? [...(route ? route.modes : []), "unavailable"] : spec.modes;
    for (const option of mode.options) { option.disabled = !modes.includes(option.value); option.hidden = option.disabled; }
    if (!modes.includes(mode.value)) mode.value = modes[0];
    const local = provider.value.startsWith("local_") || provider.value === "ollama";
    const tokens = field("max_tokens");
    const optional = mode.value === "completion" && !local;
    tokens.min = optional ? "1" : "128";
    if (optional) tokens.removeAttribute("max"); else tokens.max = "4096";
    tokens.placeholder = optional ? "Por defecto del proveedor" : "2000";
    if (changedProvider) tokens.value = "";
    endpoint.readOnly = !local;
    if (provider.value === "litellm") endpoint.value = route && mode.value !== "unavailable" ? route.base : "";
    else if (!local) endpoint.value = spec.base;
    hint.textContent = mode.value === "unavailable"
      ? "Perfil configurable, sin ejecución: falta verificar el contrato de esta operación en la integración. No se inicia sesión ni se prueban credenciales."
      : "Operación compatible con el adaptador. El modelo concreto, la clave, la cuota y la conexión siguen sin probar. Guardar no llama al proveedor.";
    picker.hidden = provider.value !== "openrouter";
    choices.value = model.value;
    previous = provider.value;
    previousFamily = family;
  }
  provider.addEventListener("change", () => update(true));
  model.addEventListener("input", () => update());
  mode.addEventListener("change", () => update());
  update();
}
