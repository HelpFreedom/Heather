async function postWorkForm(expected, destination, preflight, address, password, identifier) {
  const current = new URL(location.href);
  current.hash = "";
  if (current.href !== expected || new URL(destination).origin !== current.origin) return {error: "unsafe_target"};
  const forms = Array.from(document.forms).filter(form =>
    form.method.toLowerCase() === "post" && form.action === destination && form.querySelector("input[type=password]") &&
    !form.querySelector("input[type=file],[autocomplete^=cc-]"));
  if (forms.length !== 1) return {error: "target_unavailable"};
  const form = forms[0];
  const inputs = Array.from(form.querySelectorAll("input:not([disabled])")).filter(input => input.name);
  const emailField = input => input.type === "email" || (input.type === "text" &&
    /(?:^|[_.[\]-])e?mail(?:$|[_.[\]-])/i.test(input.name));
  const usernameField = input => input.type === "text" && !emailField(input) &&
    (input.autocomplete === "username" || /(?:^|[_.[\]-])(?:username|user_name|login)(?:$|[_.[\]-])/i.test(input.name));
  const names = inputs.filter(input => emailField(input) || usernameField(input));
  const passwords = inputs.filter(input => input.type === "password");
  const csrf = inputs.filter(input => input.type === "hidden" && /^(?:(?:csrf|xsrf)(?:[_-]?token)?|authenticity_token|csrfmiddlewaretoken|__RequestVerificationToken)$/i.test(input.name));
  const allowed = new Set([...names, ...passwords, ...csrf]);
  const kind = names.length === 1 && emailField(names[0]) ? "email" : "username";
  if (form.querySelector("[data-sitekey], iframe, [autocomplete=one-time-code], [name*=captcha i], [name*=turnstile i]") ||
      Array.from(form.elements).some(element => !element.disabled && element.required && !allowed.has(element))) {
    return preflight ? {state: "interactive_registration"} : {error: "target_unavailable"};
  }
  // Configured email login pages may call their single text field "username".
  // Registration discovery requires an unambiguous identifier and a newly observed first-party form.
  if (names.length !== 1 || !passwords.length || passwords.length > 2 ||
      identifier === "username" && kind !== "username" ||
      identifier === "discover" && !preflight) return {error: "target_unavailable"};
  form.scrollIntoView({block: "center"});
  if (preflight) return {state: "form_observed", identifier: kind};
  // Reflect the public identifier and the action on the actual visible form. Keep the password out of its DOM.
  names[0].value = address;
  const status = document.createElement("output");
  status.setAttribute("aria-live", "polite");
  status.textContent = "Хизер отправляет рабочую форму…";
  form.prepend(status);
  const data = new URLSearchParams();
  for (const input of csrf) data.append(input.name, input.value);
  data.set(names[0].name, address);
  for (const input of passwords) data.set(input.name, password);
  const page = window;
  let resp;
  try {
    resp = await page.fetch(destination, {method: "POST", body: data, mode: "same-origin",
      credentials: "same-origin", cache: "no-store", redirect: "manual", referrerPolicy: "same-origin"});
  } catch {
    status.textContent = "Firefox не получил ответ на отправку формы Хизер.";
    return {error: "network_error"};
  }
  if (!(resp.ok || resp.type === "opaqueredirect")) {
    status.textContent = "Сайт не принял рабочую форму Хизер.";
    return resp.status >= 400 && resp.status <= 599 ? {httpStatus: resp.status} : {error: "browser_error"};
  }
  status.textContent = "Хизер отправила форму. Результат проверяется отдельно.";
  return {state: "submitted"};
}
