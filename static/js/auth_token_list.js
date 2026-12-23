document.querySelectorAll("[data-token-id]").forEach((toggleButton) => {
    const id = toggleButton.dataset.tokenId;
    const hiddenToken = document.getElementById('token-hidden-' + id);
    const revealedToken = document.getElementById('token-revealed-' + id);
    const revealLabel = document.getElementById('token-reveal-label-' + id);
    const hideLabel = document.getElementById('token-hide-label-' + id);

    toggleButton.addEventListener("click", () => {
        const reveal = revealedToken.classList.contains('hidden');

        hiddenToken.classList.toggle('hidden', reveal);
        revealedToken.classList.toggle('hidden', !reveal);
        revealLabel.classList.toggle('hidden', reveal);
        hideLabel.classList.toggle('hidden', !reveal);
        toggleButton.setAttribute('aria-expanded', reveal);
    });
});
