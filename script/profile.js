// Modal elements
const editModal = document.getElementById('editProfileModal');
const passwordModal = document.getElementById('changePasswordModal');
const logoutModal = document.getElementById('logoutModal');

// Buttons that open each modal
const openEditBtn = document.getElementById('openEditProfileBtn');
const openPasswordBtn = document.getElementById('openChangePasswordBtn');
const openLogoutBtn = document.getElementById('openLogoutModalBtn');

// Close, cancel, and confirm buttons inside modals
const closeEditBtn = document.getElementById('closeEditModalBtn');
const cancelEditBtn = document.getElementById('cancelEditModalBtn');
const closePasswordBtn = document.getElementById('closePasswordModalBtn');
const cancelPasswordBtn = document.getElementById('cancelPasswordModalBtn');
const closeLogoutBtn = document.getElementById('closeLogoutModalBtn');
const cancelLogoutBtn = document.getElementById('cancelLogoutModalBtn');
const confirmLogoutBtn = document.getElementById('confirmLogoutBtn');

// Read-only text fields and header/card labels
const dispFirstName = document.getElementById('dispFirstName');
const dispLastName = document.getElementById('dispLastName');
const dispUsername = document.getElementById('dispUsername');
const dispBirthdate = document.getElementById('dispBirthdate');
const dispEmail = document.getElementById('dispEmail');
const profileCardName = document.getElementById('profileCardName');
const headerUserName = document.getElementById('headerUserName');
const memberSinceText = document.getElementById('memberSinceText');

// Edit profile modal inputs
const inputFirstName = document.getElementById('inputFirstName');
const inputLastName = document.getElementById('inputLastName');
const inputUsername = document.getElementById('inputUsername');
const inputEmail = document.getElementById('inputEmail');
const inputBirthdate = document.getElementById('inputBirthdate');

// Avatar file input and avatar images
const avatarFileInput = document.getElementById('avatarFileInput');
const profileCardAvatar = document.getElementById('profileCardAvatar');
const headerUserAvatar = document.getElementById('headerUserAvatar');

// Holds the loaded user record
let currentUser = null;

// Creates and auto-removes a toast notification ('success' or 'error')
function showToast(message, type = 'success') {
    // Reuse existing toast container or create one on first toast
    let container = document.querySelector('.toast-container');
    if (!container) {
        container = document.createElement('div');
        container.className = 'toast-container';
        document.body.appendChild(container);
    }

    // Build toast element with status badge and message
    const toast = document.createElement('div');
    toast.className = `toast ${type}`;
    toast.innerHTML = `
        <span class="toast-badge">${type === 'error' ? '!' : '✓'}</span>
        <span>${message}</span>
    `;
    container.appendChild(toast);

    // Slide out and remove after 3.2 seconds
    setTimeout(() => {
        toast.classList.add('hide');
        toast.addEventListener('animationend', () => toast.remove());
    }, 3200);
}

// Formats a YYYY-MM-DD date string into "Month Day, Year"
function formatBirthdate(isoDate) {
    if (!isoDate) return 'Not set';
    const [year, month, day] = isoDate.split('-');
    const dateObj = new Date(year, month - 1, day);
    return dateObj.toLocaleDateString('en-US', { month: 'long', day: 'numeric', year: 'numeric' });
}

// Formats membership date from member_since or created_at
function formatMemberSince(user) {
    if (user?.member_since) {
        return `Member Since: ${user.member_since}`;
    }
    if (user?.created_at) {
        const dateObj = new Date(user.created_at);
        return 'Member Since: ' + dateObj.toLocaleDateString('en-US', { month: 'long', year: 'numeric' });
    }
    return 'Member Since: —';
}

// Updates all profile fields, names, join date, and avatars in the UI
function renderUser(user) {
    currentUser = user;
    const firstName = user.first_name || '';
    const lastName = user.last_name || '';
    const fullName = `${firstName} ${lastName}`.trim() || user.username || 'User';

    // Fill read-only Account Details boxes
    dispFirstName.textContent = firstName || '—';
    dispLastName.textContent = lastName || '—';
    dispUsername.textContent = user.username || '—';
    dispEmail.textContent = user.email || '—';
    dispBirthdate.textContent = formatBirthdate(user.birthdate);

    // Fill profile card name, header name, and join date
    profileCardName.textContent = fullName;
    headerUserName.textContent = fullName;
    if (memberSinceText) {
        memberSinceText.textContent = formatMemberSince(user);
    }

    // Fall back to an initials avatar when user.avatar_url is empty
    const initials = `${firstName[0] || ''}${lastName[0] || ''}`.toUpperCase() || 'U';
    const fallbackAvatar = `https://placehold.co/200x200/F4DAFF/794A98?text=${initials}`;
    const avatarSrc = user.avatar_url || fallbackAvatar;
    profileCardAvatar.src = avatarSrc;
    headerUserAvatar.src = avatarSrc;
}

// Loads the current user from /api/me, or redirects to index.html if logged out (401)
async function loadProfile() {
    try {
        const res = await fetch('/api/me');
        if (res.status === 401) {
            window.location.href = 'index.html';
            return;
        }
        const data = await res.json();
        if (data.user) {
            renderUser(data.user);
        }
    } catch (err) {
        console.error('Failed to load profile:', err);
    }
}

// Fetch profile data once initial HTML is parsed
document.addEventListener('DOMContentLoaded', loadProfile);

// Toggles password inputs between masked ('password') and plain text ('text')
document.querySelectorAll('.toggle-password-btn').forEach((btn) => {
    btn.addEventListener('click', () => {
        const input = document.getElementById(btn.dataset.target);
        if (!input) return;
        const isHidden = input.type === 'password';
        input.type = isHidden ? 'text' : 'password';
        btn.classList.toggle('active', isHidden);
        btn.setAttribute('aria-label', isHidden ? 'Hide password' : 'Show password');
    });
});

// Uploads selected avatar image to /api/profile/avatar
avatarFileInput.addEventListener('change', async (e) => {
    const file = e.target.files[0];
    if (!file) return;

    const formData = new FormData();
    formData.append('avatar', file);

    try {
        const res = await fetch('/api/profile/avatar', {
            method: 'POST',
            body: formData
        });
        const data = await res.json();

        if (!res.ok || !data.success) {
            showToast(data.error || 'Failed to upload profile picture.', 'error');
            return;
        }

        // Update cached user and both avatar images on screen
        if (currentUser && data.avatar_url) {
            currentUser.avatar_url = data.avatar_url;
        }
        profileCardAvatar.src = data.avatar_url;
        headerUserAvatar.src = data.avatar_url;
        showToast('Profile picture updated!');
    } catch (err) {
        console.error(err);
        showToast('Network error while uploading picture.', 'error');
    } finally {
        // Reset file input so re-selecting the same file still triggers change
        avatarFileInput.value = '';
    }
});

// Closes all modals
function closeAllModals() {
    editModal.classList.remove('active');
    passwordModal.classList.remove('active');
    logoutModal.classList.remove('active');
}

// Opens Edit Profile modal and populates inputs with currentUser values
openEditBtn.addEventListener('click', () => {
    closeAllModals();
    if (currentUser) {
        inputFirstName.value = currentUser.first_name || '';
        inputLastName.value = currentUser.last_name || '';
        inputUsername.value = currentUser.username || '';
        inputEmail.value = currentUser.email || '';
        inputBirthdate.value = currentUser.birthdate || '';
    }
    editModal.classList.add('active');
});

// Opens Change Password modal
openPasswordBtn.addEventListener('click', () => {
    closeAllModals();
    passwordModal.classList.add('active');
});

// Opens Logout confirmation modal
openLogoutBtn.addEventListener('click', () => {
    closeAllModals();
    logoutModal.classList.add('active');
});

// Modal close and cancel button listeners
closeEditBtn.addEventListener('click', closeAllModals);
cancelEditBtn.addEventListener('click', closeAllModals);
closePasswordBtn.addEventListener('click', closeAllModals);
cancelPasswordBtn.addEventListener('click', closeAllModals);
closeLogoutBtn.addEventListener('click', closeAllModals);
cancelLogoutBtn.addEventListener('click', closeAllModals);

// Closes open modal when clicking outside .modal-card onto the overlay backdrop
window.addEventListener('click', (e) => {
    if (e.target === editModal || e.target === passwordModal || e.target === logoutModal) {
        closeAllModals();
    }
});

// Closes open modal on Escape key press
window.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') closeAllModals();
});

// Submits updated profile fields via PUT /api/profile
document.getElementById('editProfileForm').addEventListener('submit', async (e) => {
    e.preventDefault();

    const payload = {
        firstName: inputFirstName.value.trim(),
        lastName: inputLastName.value.trim(),
        username: inputUsername.value.trim(),
        email: inputEmail.value.trim(),
        birthdate: inputBirthdate.value.trim()
    };

    try {
        const res = await fetch('/api/profile', {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload)
        });
        const data = await res.json();

        if (!res.ok || !data.success) {
            showToast(data.error || 'Could not update profile.', 'error');
            return;
        }

        renderUser(data.user);
        closeAllModals();
        showToast('Profile updated successfully!');
    } catch (err) {
        console.error(err);
        showToast('Network error while updating profile.', 'error');
    }
});

// Validates password strength (8+ chars, uppercase, lowercase, digit, special char)
function isStrongPassword(password) {
    return (
        password.length >= 8 &&
        /[A-Z]/.test(password) &&
        /[a-z]/.test(password) &&
        /\d/.test(password) &&
        /[^A-Za-z0-9]/.test(password)
    );
}

// Validates and submits password change via PUT /api/profile/password
document.getElementById('changePasswordForm').addEventListener('submit', async (e) => {
    e.preventDefault();
    const currentPassword = document.getElementById('currentPassword').value;
    const newPassword = document.getElementById('newPassword').value;
    const confirmPassword = document.getElementById('confirmPassword').value;

    // Check password complexity before sending request
    if (!isStrongPassword(newPassword)) {
        showToast('Password must be 8+ chars with uppercase, lowercase, a number, and a special character.', 'error');
        return;
    }

    // Make sure new and confirm password match
    if (newPassword !== confirmPassword) {
        showToast('New passwords do not match.', 'error');
        return;
    }

    try {
        const res = await fetch('/api/profile/password', {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ currentPassword, newPassword })
        });
        const data = await res.json();

        if (!res.ok || !data.success) {
            showToast(data.error || 'Could not update password.', 'error');
            return;
        }

        closeAllModals();
        showToast('Password updated successfully!');
        document.getElementById('changePasswordForm').reset();
    } catch (err) {
        console.error(err);
        showToast('Network error while updating password.', 'error');
    }
});

// Calls /api/logout and sends user back to index.html
confirmLogoutBtn.addEventListener('click', async () => {
    try {
        await fetch('/api/logout', { method: 'POST' });
    } finally {
        window.location.href = 'index.html';
    }
});