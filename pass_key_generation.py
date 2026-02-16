import secrets
import string

def generate_secure_passkey(length=32):
    """
    Generates a secure random passkey containing letters and digits.
    
    Args:
        length (int): The length of the passkey. Default is 32.
        
    Returns:
        str: A secure random string.
    """
    # Combination of ascii letters (lowercase + uppercase) and digits
    alphabet = string.ascii_letters + string.digits
    passkey = ''.join(secrets.choice(alphabet) for _ in range(length))
    return passkey

if __name__ == "__main__":
    # Generate Passkey
    new_passkey = generate_secure_passkey()

    print("--- New Secure Passkey ---")
    print(new_passkey)
    print("--------------------------")
    print(f"Length: {len(new_passkey)} characters")