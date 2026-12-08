import 'package:flutter/material.dart';
import 'package:shared_preferences/shared_preferences.dart';

import '../../config/app_theme.dart';
import '../../services/api_service.dart';

/// New driver sign-up. Needs the driver code given out by the bus operator.
/// On success the driver is logged in and kept logged in, and this screen
/// closes with `true`.
class DriverRegister extends StatefulWidget {
  const DriverRegister({super.key});

  @override
  State<DriverRegister> createState() => _DriverRegisterState();
}

class _DriverRegisterState extends State<DriverRegister> {
  final _formKey = GlobalKey<FormState>();
  final _nameController = TextEditingController();
  final _usernameController = TextEditingController();
  final _phoneController = TextEditingController();
  final _passwordController = TextEditingController();
  final _confirmController = TextEditingController();
  final _codeController = TextEditingController();
  final ApiService _apiService = ApiService();

  bool _isLoading = false;
  bool _hidePassword = true;
  String? _serverError;

  static final RegExp _usernamePattern = RegExp(r'^[A-Za-z0-9_.-]{3,30}$');

  @override
  void dispose() {
    _nameController.dispose();
    _usernameController.dispose();
    _phoneController.dispose();
    _passwordController.dispose();
    _confirmController.dispose();
    _codeController.dispose();
    super.dispose();
  }

  Future<void> _submit() async {
    setState(() => _serverError = null);
    if (!(_formKey.currentState?.validate() ?? false)) return;

    setState(() => _isLoading = true);
    final result = await _apiService.registerDriver(
      username: _usernameController.text.trim(),
      password: _passwordController.text,
      driverCode: _codeController.text.trim(),
      fullName: _nameController.text.trim(),
      phone: _phoneController.text.trim(),
    );
    if (!mounted) return;

    if (result["token"] != null) {
      final prefs = await SharedPreferences.getInstance();
      await prefs.setBool("remember_driver", true);
      if (!mounted) return;
      ScaffoldMessenger.of(context).showSnackBar(
        const SnackBar(
          content: Text("Account created. You are now logged in."),
          backgroundColor: AppTheme.primaryEmerald,
        ),
      );
      Navigator.of(context).pop(true);
    } else {
      setState(() {
        _isLoading = false;
        _serverError = (result["error"] ?? "Sign-up failed. Please try again.").toString();
      });
    }
  }

  InputDecoration _decoration(String label, IconData icon, {String? hint, Widget? suffix}) {
    return InputDecoration(
      labelText: label,
      hintText: hint,
      prefixIcon: Icon(icon, color: AppTheme.primaryEmerald),
      suffixIcon: suffix,
      border: OutlineInputBorder(borderRadius: BorderRadius.circular(14)),
      focusedBorder: OutlineInputBorder(
        borderRadius: BorderRadius.circular(14),
        borderSide: const BorderSide(color: AppTheme.primaryEmerald, width: 2),
      ),
    );
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      backgroundColor: AppTheme.bgMint,
      appBar: AppBar(
        backgroundColor: AppTheme.bgMint,
        elevation: 0,
        title: const Text(
          "New Driver Account",
          style: TextStyle(fontWeight: FontWeight.bold, color: AppTheme.textPrimary),
        ),
      ),
      body: SafeArea(
        child: SingleChildScrollView(
          padding: const EdgeInsets.all(24.0),
          child: Form(
            key: _formKey,
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.stretch,
              children: [
                const Text(
                  "Create your driver login. You need the driver code from your bus operator.",
                  textAlign: TextAlign.center,
                  style: TextStyle(color: AppTheme.textSecondary, fontSize: 13),
                ),
                const SizedBox(height: 22),
                TextFormField(
                  controller: _nameController,
                  textInputAction: TextInputAction.next,
                  textCapitalization: TextCapitalization.words,
                  decoration: _decoration("Full name (optional)", Icons.badge_rounded),
                ),
                const SizedBox(height: 14),
                TextFormField(
                  controller: _usernameController,
                  textInputAction: TextInputAction.next,
                  autocorrect: false,
                  decoration: _decoration("Username", Icons.person_rounded, hint: "e.g. ravi_kumar"),
                  validator: (v) {
                    final value = (v ?? "").trim();
                    if (value.isEmpty) return "Choose a username";
                    if (!_usernamePattern.hasMatch(value)) {
                      return "3-30 letters or numbers (_ . - allowed, no spaces)";
                    }
                    return null;
                  },
                ),
                const SizedBox(height: 14),
                TextFormField(
                  controller: _phoneController,
                  keyboardType: TextInputType.phone,
                  textInputAction: TextInputAction.next,
                  decoration: _decoration("Phone number (optional)", Icons.phone_rounded),
                  validator: (v) {
                    final value = (v ?? "").replaceAll(RegExp(r'[\s-]'), "");
                    if (value.isEmpty) return null;
                    if (!RegExp(r'^\+?\d{10,13}$').hasMatch(value)) return "Enter a 10-digit phone number";
                    return null;
                  },
                ),
                const SizedBox(height: 14),
                TextFormField(
                  controller: _passwordController,
                  obscureText: _hidePassword,
                  textInputAction: TextInputAction.next,
                  decoration: _decoration(
                    "Password",
                    Icons.lock_rounded,
                    hint: "At least 8 characters",
                    suffix: IconButton(
                      icon: Icon(_hidePassword ? Icons.visibility_rounded : Icons.visibility_off_rounded),
                      onPressed: () => setState(() => _hidePassword = !_hidePassword),
                    ),
                  ),
                  validator: (v) {
                    final value = v ?? "";
                    if (value.length < 8) return "Use at least 8 characters";
                    if (RegExp(r'^\d+$').hasMatch(value)) return "Don't use only numbers";
                    return null;
                  },
                ),
                const SizedBox(height: 14),
                TextFormField(
                  controller: _confirmController,
                  obscureText: _hidePassword,
                  textInputAction: TextInputAction.next,
                  decoration: _decoration("Confirm password", Icons.lock_outline_rounded),
                  validator: (v) => v != _passwordController.text ? "Passwords do not match" : null,
                ),
                const SizedBox(height: 14),
                TextFormField(
                  controller: _codeController,
                  textInputAction: TextInputAction.done,
                  textCapitalization: TextCapitalization.characters,
                  autocorrect: false,
                  onFieldSubmitted: (_) {
                    if (!_isLoading) _submit();
                  },
                  decoration: _decoration("Driver code", Icons.vpn_key_rounded, hint: "From your bus operator"),
                  validator: (v) => (v ?? "").trim().isEmpty ? "Enter the driver code" : null,
                ),
                if (_serverError != null) ...[
                  const SizedBox(height: 16),
                  Container(
                    padding: const EdgeInsets.all(12),
                    decoration: BoxDecoration(
                      color: Colors.red.shade50,
                      borderRadius: BorderRadius.circular(12),
                      border: Border.all(color: Colors.red.shade200),
                    ),
                    child: Text(
                      _serverError!,
                      style: TextStyle(color: Colors.red.shade800, fontWeight: FontWeight.w600),
                    ),
                  ),
                ],
                const SizedBox(height: 22),
                SizedBox(
                  height: 52,
                  child: ElevatedButton(
                    style: ElevatedButton.styleFrom(
                      backgroundColor: AppTheme.primaryEmerald,
                      foregroundColor: Colors.white,
                      shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(14)),
                    ),
                    onPressed: _isLoading ? null : _submit,
                    child: _isLoading
                        ? const SizedBox(
                            height: 24,
                            width: 24,
                            child: CircularProgressIndicator(color: Colors.white, strokeWidth: 2.5),
                          )
                        : const Text(
                            "Create Account",
                            style: TextStyle(fontSize: 16, fontWeight: FontWeight.bold),
                          ),
                  ),
                ),
                const SizedBox(height: 12),
                TextButton(
                  onPressed: _isLoading ? null : () => Navigator.of(context).pop(false),
                  child: const Text(
                    "Already have an account? Log in",
                    style: TextStyle(color: AppTheme.primaryEmerald, fontWeight: FontWeight.w600),
                  ),
                ),
              ],
            ),
          ),
        ),
      ),
    );
  }
}
