"use strict";

const sort = document.getElementById("issue-sort");
sort.addEventListener("change", () => sort.form.submit());

const mainCheckbox = document.querySelector(".js-main-checkbox");
const issueCheckboxes = document.querySelectorAll(".js-issue-checkbox");

mainCheckbox?.addEventListener("change", () => {
    issueCheckboxes.forEach((checkbox) => {
        checkbox.checked = mainCheckbox.checked;
    });
});

issueCheckboxes.forEach((checkbox) => {
    checkbox.addEventListener("change", () => {
        if (!document.querySelector(".js-issue-checkbox:not(:checked)")) {
            mainCheckbox.checked = true;
        } else if (!document.querySelector(".js-issue-checkbox:checked")) {
            mainCheckbox.checked = false;
        }
    });
});

const confirmationBox = document.getElementById("deleteModal");
document.getElementById("deleteButton").addEventListener("click", () => {
    confirmationBox.style.display = "flex";
});

document.getElementById("cancelDelete").addEventListener("click", () => {
    confirmationBox.style.display = "none";
});

document.getElementById("confirmDelete").addEventListener("click", () => {
    const form = document.getElementById("issueForm");
    const action = document.createElement("input");
    action.type = "hidden";
    action.name = "action";
    action.value = "delete";
    form.appendChild(action);
    form.submit();
});
