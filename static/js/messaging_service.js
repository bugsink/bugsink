document.addEventListener('DOMContentLoaded', function () {
    const kindSelect = document.querySelector('select[name="kind"]');
    const blocks = document.querySelectorAll('.config-form-block');

    function updateConfigForms() {
        const selectedKind = kindSelect.value;

        blocks.forEach(block => {
            const blockKind = block.dataset.configKind;
            const isActive = (blockKind === selectedKind);

            block.classList.toggle('hidden', !isActive);
            block.classList.toggle('block', isActive);
            block.querySelectorAll('input, select, textarea, button').forEach(element => {
                element.disabled = !isActive;
            });
        });
    }

    updateConfigForms();  // Initialize on page load

    kindSelect.addEventListener('change', updateConfigForms);
});
