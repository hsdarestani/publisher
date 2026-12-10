using System.Security.Cryptography;
using System.Text.Json;
using Microsoft.AspNetCore.DataProtection;

try
{
    var provider = DataProtectionProvider.Create(new DirectoryInfo("/keys"),
        builder => builder.SetApplicationName("TaskServiceV2").DisableAutomaticKeyGeneration());
    var protector = provider.CreateProtector("taskservice-outbox-mail-v1");
    if (args is ["verify"])
    {
        const string probe = "TaskService synthetic held-mail preflight";
        return protector.Unprotect(protector.Protect(probe)) == probe ? 0 : 1;
    }

    var request = JsonSerializer.Deserialize<Capture>(Console.ReadLine() ?? "");
    if (request is null || request.Payloads.Length > 40) return 1;
    foreach (var payload in request.Payloads)
    {
        var mail = JsonSerializer.Deserialize<Mail>(protector.Unprotect(payload));
        if (mail is not null && mail.To == request.Recipient && mail.Subject == request.Subject)
        {
            Console.WriteLine(JsonSerializer.Serialize(mail.Content.Split(' ').Last()));
            return 0;
        }
    }
    return 3;
}
catch (Exception error) when (error is CryptographicException or JsonException or InvalidOperationException or IOException)
{
    return 1;
}

sealed record Capture(string Recipient, string Subject, string[] Payloads);
sealed record Mail(string To, string Subject, string Content);
