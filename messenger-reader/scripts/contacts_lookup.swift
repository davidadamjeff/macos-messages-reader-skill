import Contacts
import Foundation

struct ContactPayload: Codable {
    let name: String
    let phones: [String]
    let emails: [String]
}

struct Response: Codable {
    let ok: Bool
    let contacts: [ContactPayload]
    let error: String?
}

func emit(_ response: Response, exitCode: Int32 = 0) -> Never {
    let encoder = JSONEncoder()
    encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
    if let data = try? encoder.encode(response), let text = String(data: data, encoding: .utf8) {
        print(text)
    }
    exit(exitCode)
}

let query = CommandLine.arguments.dropFirst().joined(separator: " ").trimmingCharacters(in: .whitespacesAndNewlines)
guard !query.isEmpty else {
    emit(Response(ok: false, contacts: [], error: "Missing contact search query."), exitCode: 2)
}

let store = CNContactStore()
let status = CNContactStore.authorizationStatus(for: .contacts)

if status == .notDetermined {
    let semaphore = DispatchSemaphore(value: 0)
    var granted = false
    store.requestAccess(for: .contacts) { didGrant, _ in
        granted = didGrant
        semaphore.signal()
    }
    semaphore.wait()
    if !granted {
        emit(Response(ok: false, contacts: [], error: "Contacts permission denied."), exitCode: 3)
    }
} else if status != .authorized {
    emit(Response(ok: false, contacts: [], error: "Contacts permission denied."), exitCode: 3)
}

let keys: [CNKeyDescriptor] = [
    CNContactGivenNameKey as CNKeyDescriptor,
    CNContactFamilyNameKey as CNKeyDescriptor,
    CNContactNicknameKey as CNKeyDescriptor,
    CNContactOrganizationNameKey as CNKeyDescriptor,
    CNContactPhoneNumbersKey as CNKeyDescriptor,
    CNContactEmailAddressesKey as CNKeyDescriptor,
]

func normalizedPhone(_ value: String) -> String {
    value.filter { $0.isNumber }
}

func phoneMatches(_ left: String, _ right: String) -> Bool {
    let a = normalizedPhone(left)
    let b = normalizedPhone(right)
    let length = min(a.count, b.count)
    return length >= 7 && a.suffix(length) == b.suffix(length)
}

do {
    let normalizedQueryPhone = normalizedPhone(query)
    let isPhoneQuery = normalizedQueryPhone.count >= 7
    let isEmailQuery = query.contains("@")
    let contacts: [CNContact]

    if isPhoneQuery || isEmailQuery {
        var matches: [CNContact] = []
        let request = CNContactFetchRequest(keysToFetch: keys)
        try store.enumerateContacts(with: request) { contact, _ in
            if isPhoneQuery && contact.phoneNumbers.contains(where: { phoneMatches($0.value.stringValue, query) }) {
                matches.append(contact)
            } else if isEmailQuery && contact.emailAddresses.contains(where: {
                String($0.value).localizedCaseInsensitiveCompare(query) == .orderedSame
            }) {
                matches.append(contact)
            }
        }
        contacts = matches
    } else {
        let predicate = CNContact.predicateForContacts(matchingName: query)
        contacts = try store.unifiedContacts(matching: predicate, keysToFetch: keys)
    }

    let payloads = contacts.map { contact -> ContactPayload in
        var nameParts = [contact.givenName, contact.familyName].filter { !$0.isEmpty }
        if nameParts.isEmpty && !contact.nickname.isEmpty {
            nameParts = [contact.nickname]
        }
        if nameParts.isEmpty && !contact.organizationName.isEmpty {
            nameParts = [contact.organizationName]
        }
        let name = nameParts.isEmpty ? "(unnamed)" : nameParts.joined(separator: " ")
        let phones = contact.phoneNumbers.map { $0.value.stringValue }
        let emails = contact.emailAddresses.map { String($0.value) }
        return ContactPayload(name: name, phones: phones, emails: emails)
    }
    emit(Response(ok: true, contacts: payloads, error: nil))
} catch {
    emit(Response(ok: false, contacts: [], error: String(describing: error)), exitCode: 1)
}
