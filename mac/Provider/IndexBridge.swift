import Foundation

extension AstraProviderItem: AstraFetchItem {}

extension AstraFetchHandler {
    convenience init(source: any AstraRangeSource, temporaryDirectory: URL, index: AstraProviderIndex) {
        self.init(source: source, temporaryDirectory: temporaryDirectory) { id, requested in
            try index.item(id, matching: requested)
        }
    }
}
